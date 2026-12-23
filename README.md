# Purchasing dept

One place for every project's BOMs, and (soon) the cheapest way to buy them
from anywhere on the web, shipping included.

Design: [Parts ordering tool: design](https://claude.ai/artifact/BaCzg8wvEyqRXELMewQWPb).
Built in four steps:

1. **Store and editor**: projects, BOM variants, lines, inventory, a
   "to buy" rollup, a JSON API, and the alarm clock BOM import.
2. **Pricing and order proposals**: a browser worker reads prices, stock and
   ship times from supplier sites (LCSC and AliExpress so far), and the
   proposal picks the cheapest total across all of them.
3. Specs and swaps: turn lines into testable specs and find cheaper parts that meet them.
4. Optimizer and export: cheapest total landed cost, swap review, cart CSVs.

## Pages

- **Parts** (home): every part of every project in one table, a filter under each heading and click-to-sort headings. Parts you already have sit at the bottom by default. Filter the Project column to see one project; filters live in the address bar, so a view can be bookmarked.
- **Projects**: notes and variants (which to build, how many).
- **Inventory** and **To buy**.
- **Order proposal** and **Orders**: what to buy, what you bought, what arrived.
- **Questions**: what Claudes need answered. **History**: every change, with undo. **Claude**: the connector.

## Prices and proposals

- **Offers**: ways to buy a candidate at a supplier: price breaks per piece,
  minimum and multiple (packs), stock, ship days, and how sure the match is:
  *exact*, *pick in listing* (the part is one choice in a multi-part listing),
  *needs a look* (a person accepts or marks it wrong), *accepted*, *rejected*.
- **Price worker** (`PD_WORKER=1`): a thread in the app driving headless
  Chromium. Every hour it queues lookups for each live candidate of the lines
  the Build variants need, skipping any done in the last day; "Look up all
  prices again now" forces a refresh. It never signs in or checks out.
  Recipes live in `purchasing/recipes/`: LCSC (its search endpoint, called from
  inside its own page) and AliExpress (search result cards). Digi-Key and
  Mouser block headless browsers, so their prices are entered by hand for now.
- **Suppliers**: ship days, flat shipping, free-shipping threshold, tariff %,
  and the part categories that are high risk there (warning only).
- **Order proposal**: tries every set of suppliers, gives each line its
  cheapest usable offer among all its ranked candidates, adds shipping and
  tariff, and keeps the cheapest total. Shows swaps, high-risk parts, the
  runner-up and its gap, free-shipping top-up hints, and lines without a price.
  An optional need-by date drops offers that ship too slowly.

## Alternatives, the picked part and swap effort

Each line has the part **picked for the design** right now (`picked_candidate_id`, or none = undecided) and a list of alternatives. Each alternative can carry an **interchange level** against the pick: `drop-in`, `small` (same board; a value, setting or firmware changes), `board` (footprint, pinout or part count), `redesign`, or not judged, with a note, an evidence link and the pick it was judged against (a judgment goes out of date when the pick changes). Judging is a Claude's or a person's job.

Once a week the worker **searches each supplier for every line's spec** (or the line's own `search` terms) and adds products that share the query's words and agree with the spec's values as **suggested** alternatives, cheapest first. Accept or reject them on the parts page; rejected ones aren't suggested again.

Proposals use the pick, drop-ins, and accepted alternatives nobody has judged yet (flagged "not judged"). Suggestions and swaps that change the design are listed apart, under "Other options", with the total they would give. Pinned lines use only the pick.

## Claudes and the MCP server

This app is the single source of truth for BOMs. Claudes in other projects read and change their own BOMs through an MCP server at `<PD_PUBLIC_URL>/mcp` (add it as a custom connector in Claude). `purchasing/briefing.md` tells them how it all works; the `get_briefing` tool serves it, so that file is the one to edit.

- **Sign-in** is OAuth: Claude registers itself, you approve it on `/connect` behind the normal password, and it gets a one-hour token that it renews. Only Claude's own callback addresses can register. Changing the password, or "Sign every Claude out", ends every sign-in. All projects share one sign-in, so the name in the history is what the calling Claude said it is.
- **History** (`purchasing/history.py`): temporary triggers on each connection record every changed row, grouped per action, with who and why. Undo reverses one action, and refuses when something it touched has changed since. The price worker's own finds are left out.
- **Your choices stand**: a Claude can't replace a pick, pin or rejection made on the site unless it quotes your approval, which the history keeps.
- **Stale saves are refused**: editing a line takes the `rev` that was read with it.
- **Alternative designs**: a set of line changes (swap, add, remove) plus a link to the work, `wanted` → `in progress` → `ready` → `adopted`. Ready ones are tried in every order proposal. Small changes may start freely; board changes and redesigns wait for you unless that project's switch is on.
- **Lines are archived**, not deleted, and can be put back from the project page.

## Cart exports

Each supplier's cart on the order proposal page comes with a way to fill that supplier's real cart without retyping: **Digi-Key** gets FastAdd links that put the parts straight in your cart (it wants Digi-Key part numbers, so enter "their part no." with a hand-entered price; otherwise the manufacturer part number is sent), **LCSC** and **Mouser** get CSVs laid out for their BOM upload tools, and every cart has a plain CSV with links. `/proposal/carts.csv` has every cart in one file, and `/api/proposal/carts/{supplier_id}` returns the same for scripts. Nothing signs in or checks out.

## Model

- **Project**: a thing you build, with a link to its source doc.
- **Line**: one thing the project needs: function, a loose **spec** (what it must
  do), qty per build, and status **Order / Have it / Skip**. **Pin** means only
  the top-ranked part will do; **FP free** means the footprint can change too
  (breadboard builds).
- **Candidates**: every part known to fit a line, ranked best first, from your
  BOM, from you, from Claude (unverified) or, later, from supplier search.
  Reject a candidate to keep it listed but out of the running. Generic listings
  (an AliExpress assortment, say) are candidates too.
- **Variant**: a full BOM made of some of the project's lines, so variants share
  lines they have in common (VFD vs big OLED clock; USB-C vs 12 V tentacle).
  Tick **Build** and set how many to put it on the shopping list. A variant can
  override a line's qty.
- **Inventory**: parts on hand across all projects. Items with an MPN are
  subtracted from the shopping list.

Lines never name a supplier, and a part is never ruled out for being out of stock somewhere: which supplier each part comes from is decided by the order proposal, from every ranked candidate.

The SQLite database is the source of truth. Claude Docs BOMs are imported once.

## Run

```sh
pip install -e '.[dev]'
export PD_DB_PATH=purchasing.db        # default
purchasing-import data/import/alarm-clock.json
purchasing-import --alternatives data/import/alarm-clock-alternatives.json
uvicorn --factory purchasing.app:create_app --reload
pytest
```

Login is one password with any user name: a form in the browser, or HTTP basic auth for scripts. On first start with no
password the app prints a one-time setup token to its log and serves only
`/setup`, where you enter the token and choose the password (stored as a
PBKDF2 hash in the database). `PD_PASSWORD` sets a fixed password instead, and
`PD_AUTH=open` turns login off (only behind another auth layer; tests use it).
`PD_DB_PATH` (or `DATABASE_PATH`) picks the database file; before an upgrade changes
its format, a copy is kept beside it. `PD_PUBLIC_URL` (such as `https://parts.example`)
turns on the MCP server.

Docker: `docker build -t purchasing . && docker run -p 8000:8000 -v pd:/data -e PD_PASSWORD=... purchasing`.

## API

JSON under `/api` (interactive docs at `/docs`):

| Method | Path | |
|---|---|---|
| GET, POST | `/api/projects` | list, create |
| GET, PATCH, DELETE | `/api/projects/{id}` | full project with lines and variants |
| POST | `/api/projects/{id}/lines` | add a line (goes into every variant unless `variant_ids` is given) |
| PATCH, DELETE | `/api/lines/{id}` | DELETE archives it; `{"archived": false}` puts it back |
| POST | `/api/projects/{id}/variants` | |
| PATCH, DELETE | `/api/variants/{id}` | |
| GET, POST | `/api/lines/{id}/candidates` | ranked alternatives; POST takes an optional `rank` (1 = best) |
| PUT | `/api/lines/{id}/candidates/order` | `{"ids": [...]}` best first |
| PATCH, DELETE | `/api/candidates/{id}` | e.g. `{"rejected": true}` |
| POST | `/api/candidates/{id}/move` | `{"delta": -1}` moves it up one |
| PUT, DELETE | `/api/variants/{vid}/lines/{lid}` | add a line to a variant (optional `{"qty": n}` override), remove it |
| PATCH, DELETE | `/api/designs/{id}` | alternative designs |
| PATCH | `/api/orders/{id}` | e.g. `{"status": "arrived"}` |
| GET, POST | `/api/inventory` | |
| PATCH, DELETE | `/api/inventory/{id}` | |
| GET | `/api/demand` | what the variants marked Build need |
| GET | `/api/proposal?need_by=YYYY-MM-DD` | the cheapest order |
| GET, POST | `/api/candidates/{id}/offers` | offers for a candidate; POST adds one by hand |
| PATCH, DELETE | `/api/offers/{id}` | e.g. `{"match": "accepted"}` |
| GET, POST, PATCH | `/api/suppliers[/{id}]` | shipping, tariff, high-risk categories |
| POST | `/api/prices/refresh` | queue every lookup now |
| GET | `/api/prices/status` | the lookup queue |
| POST | `/api/import?replace=false` | import a BOM in the format of `data/import/*.json` |
