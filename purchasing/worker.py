"""The price worker: looks up candidates at supplier sites with headless Chromium.

It runs as a thread inside the app (PD_WORKER=1). Every hour it queues a
lookup for each live candidate of the lines the Build variants need, unless
that lookup ran in the last day, so proposals stay fresh without asking. It
never signs in and never checks out.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from datetime import date
from typing import Callable

from . import db, discovery, history, offers, store
from .recipes import RECIPES, query_for

log = logging.getLogger("purchasing.worker")

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/127.0.0.0 Safari/537.36")
REFRESH_EVERY = 3600
PAUSE = (3.0, 7.0)  # seconds between lookups, to be polite
BLOCKED_PAUSE = 6 * 3600  # a supplier that shows a bot check is left alone this long


def wanted_candidates(conn) -> list[int]:
    """Live candidates of every line the Build variants still need to buy.

    Suggestions are left out (the weekly spec search keeps their prices), and
    so are listings found by search that have no part number to look up: the
    search refreshes those too."""
    lines = [i["line_id"] for i in store.demand(conn)["items"] if i["to_buy"] > 0]
    if not lines:
        return []
    rows = conn.execute(
        f"SELECT id FROM candidates WHERE NOT rejected AND NOT suggested"
        f" AND NOT (mpn = '' AND source IN ({', '.join('?' * len(RECIPES))}))"
        f" AND line_id IN ({', '.join('?' * len(lines))}) ORDER BY line_id, rank",
        [*RECIPES, *lines],
    )
    return [r["id"] for r in rows]


def run_job(conn, job: dict, fetch: Callable[[str, str], object], today: date | None = None) -> int:
    """Do one lookup. `fetch(recipe, query)` returns the raw page data."""
    cand = store.get_candidate(conn, job["candidate_id"])
    line = store.get_line(conn, cand["line_id"])
    supplier = offers.get_supplier(conn, job["supplier_id"])
    recipe = RECIPES[supplier["recipe"]]
    query = query_for(cand)
    if not query:
        return 0
    raw = fetch(supplier["recipe"], query)
    found = recipe.parse(raw, cand, line, today)
    return offers.replace_found_offers(conn, cand["id"], supplier["id"], found)


class Browser:
    """One headless Chromium, started on first use and restarted after errors."""

    def __init__(self):
        self._pw = self._browser = self._page = None

    def page(self):
        if self._page is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(args=["--no-sandbox"])
            ctx = self._browser.new_context(user_agent=UA, locale="en-US",
                                            viewport={"width": 1366, "height": 900})
            self._page = ctx.new_page()
        return self._page

    def fetch(self, recipe: str, query: str):
        return RECIPES[recipe].fetch(self.page(), query)

    def close(self):
        for thing in (self._browser, self._pw):
            try:
                if thing is self._pw and thing:
                    thing.stop()
                elif thing:
                    thing.close()
            except Exception:
                pass
        self._pw = self._browser = self._page = None


class Worker(threading.Thread):
    def __init__(self, db_path: str):
        super().__init__(daemon=True, name="price-worker")
        self.db_path = db_path
        self.stop_event = threading.Event()
        self.wake = threading.Event()
        self.paused: dict[int, float] = {}  # supplier id -> resume time

    def _maybe_pause(self, supplier_id: int, e: Exception) -> None:
        if "bot check" in str(e):
            self.paused[supplier_id] = time.time() + BLOCKED_PAUSE
            log.warning("supplier %s showed a bot check: pausing it for %d h", supplier_id, BLOCKED_PAUSE // 3600)

    def run(self):
        conn = db.connect(self.db_path)
        history.act(conn, "Price worker", "worker")
        offers.requeue_stuck(conn)
        discovery.requeue_stuck(conn)
        browser = Browser()
        last_refresh = 0.0
        while not self.stop_event.is_set():
            try:
                if time.time() - last_refresh > REFRESH_EVERY:
                    n = offers.enqueue(conn, wanted_candidates(conn))
                    m = discovery.enqueue(conn, discovery.wanted_lines(conn))
                    if n or m:
                        log.info("queued %d price lookups, %d spec searches", n, m)
                    last_refresh = time.time()
                now = time.time()
                skip = [s for s, until in self.paused.items() if until > now]
                job = offers.claim_job(conn, skip)
                search = None if job else discovery.claim_job(conn, skip)
                if not job and not search:
                    self.wake.wait(30)
                    self.wake.clear()
                    continue
                if job:
                    try:
                        found = run_job(conn, job, browser.fetch)
                        offers.finish_job(conn, job["id"], found=found)
                    except Exception as e:  # one bad page shouldn't stop the queue
                        log.warning("lookup %s failed: %s", job["id"], e)
                        offers.finish_job(conn, job["id"], error=f"{type(e).__name__}: {e}")
                        self._maybe_pause(job["supplier_id"], e)
                        browser.close()
                else:
                    try:
                        added, query = discovery.run_job(conn, search, browser.fetch)
                        discovery.finish_job(conn, search["id"], found=added, query=query)
                    except Exception as e:
                        log.warning("search %s failed: %s", search["id"], e)
                        discovery.finish_job(conn, search["id"], error=f"{type(e).__name__}: {e}")
                        self._maybe_pause(search["supplier_id"], e)
                        browser.close()
                self.stop_event.wait(random.uniform(*PAUSE))
            except Exception:
                log.exception("worker loop")
                self.stop_event.wait(30)
        browser.close()
