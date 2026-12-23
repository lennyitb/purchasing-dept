// Auto-save for the editing tables.
//   data-api + data-field   PATCH {field: value} on change
//   data-member             PUT when ticked, DELETE when unticked
//   data-delete             DELETE after confirm, then reload (or go to data-then)
(function () {
  const status = () => document.getElementById("save-status");

  function show(text, cls) {
    const el = status();
    if (!el) return;
    el.textContent = text;
    el.className = cls || "";
  }

  async function send(method, url, body) {
    show("Saving…", "busy");
    const opts = { method, headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(url, opts);
    if (!res.ok) {
      let msg = res.statusText;
      try { const j = await res.json(); msg = j.detail ? JSON.stringify(j.detail) : msg; } catch (e) {}
      show("Not saved: " + msg, "error");
      throw new Error(msg);
    }
    show("Saved", "ok");
    return res;
  }

  function valueOf(el) {
    if (el.type === "checkbox") return el.checked;
    if (el.type === "number") return el.value === "" ? (el.dataset.nullable ? null : 0) : Number(el.value);
    return el.value;
  }

  document.addEventListener("change", async (ev) => {
    const el = ev.target;
    if (el.dataset.api && el.dataset.field) {
      try {
        await send("PATCH", el.dataset.api, { [el.dataset.field]: valueOf(el) });
        if (el.dataset.field === "status") {
          const row = el.closest("tr");
          if (row) row.className = "status-" + el.value;
        }
      } catch (e) { el.classList.add("invalid"); return; }
      el.classList.remove("invalid");
      if (el.dataset.reload !== undefined) window.location.reload();
    } else if (el.dataset.member) {
      try {
        await send(el.checked ? "PUT" : "DELETE", el.dataset.member);
      } catch (e) { el.checked = !el.checked; }
    }
  });

  // Expandable candidate lists; which ones are open survives reloads.
  const OPEN_KEY = "pd-open-" + location.pathname;
  const openSet = new Set(JSON.parse(sessionStorage.getItem(OPEN_KEY) || "[]"));
  const wanted = new URLSearchParams(location.search).get("open");
  if (wanted) openSet.add("cands-" + wanted);
  function setOpen(id, open) {
    const row = document.getElementById(id);
    const btn = document.querySelector(`[data-toggle="${id}"]`);
    if (!row || !btn) return;
    row.hidden = !open;
    btn.setAttribute("aria-expanded", String(open));
    if (open) openSet.add(id); else openSet.delete(id);
    sessionStorage.setItem(OPEN_KEY, JSON.stringify([...openSet]));
  }
  document.addEventListener("DOMContentLoaded", () => {
    [...openSet].forEach((id) => setOpen(id, true));
  });

  document.addEventListener("click", async (ev) => {
    const tog = ev.target.closest("[data-toggle]");
    if (tog) {
      setOpen(tog.dataset.toggle, tog.getAttribute("aria-expanded") !== "true");
      return;
    }
    const mv = ev.target.closest("[data-move]");
    if (mv) {
      try { await send("POST", mv.dataset.move, { delta: Number(mv.dataset.delta) }); } catch (e) { return; }
      window.location.reload();
      return;
    }
    const pt = ev.target.closest("[data-patch]");
    if (pt) {
      try { await send("PATCH", pt.dataset.patch, JSON.parse(pt.dataset.body)); } catch (e) { return; }
      window.location.reload();
      return;
    }
    const btn = ev.target.closest("[data-delete]");
    if (!btn) return;
    if (btn.dataset.confirm && !window.confirm(btn.dataset.confirm)) return;
    try { await send("DELETE", btn.dataset.delete); } catch (e) { return; }
    if (btn.dataset.then) window.location = btn.dataset.then;
    else window.location.reload();
  });
})();

// Variant chips: click to add the line to a variant or take it out.
document.addEventListener("click", async (ev) => {
  const chip = ev.target.closest("button.chip[data-member]");
  if (!chip) return;
  const on = chip.getAttribute("aria-pressed") === "true";
  const res = await fetch(chip.dataset.member, { method: on ? "DELETE" : "PUT" });
  const status = document.getElementById("save-status");
  if (!res.ok) { if (status) { status.textContent = "Not saved"; status.className = "error"; } return; }
  chip.setAttribute("aria-pressed", String(!on));
  chip.classList.toggle("on", !on);
  if (status) { status.textContent = "Saved"; status.className = "ok"; }
});

// Parts table: a filter per column, click a heading to sort.
(function () {
  const table = document.getElementById("parts");
  if (!table) return;
  const STATUS_RANK = { order: 0, skip: 1, have: 2 };
  const bodies = () => [...table.querySelectorAll("tbody.line")];
  const filters = [...table.querySelectorAll("[data-filter]")];
  let sort = { key: null, dir: 1 };

  const field = (tb, name) => {
    const el = tb.querySelector(`[data-field="${name}"]`);
    if (!el) return "";
    return el.type === "checkbox" ? (el.checked ? "1" : "0") : el.value;
  };
  function value(tb, key) {
    switch (key) {
      case "project": return tb.dataset.project;
      case "parts": return tb.querySelector("td.parts").dataset.text + " " + tb.querySelector("td.parts").textContent;
      case "variants":
        return [...tb.querySelectorAll("button.chip.on")].map((c) => c.textContent).join(" ");
      case "qty": return Number(field(tb, "qty"));
      default: return field(tb, key);
    }
  }
  function matches(tb) {
    return filters.every((f) => {
      const want = f.value.trim();
      if (!want) return true;
      const key = f.dataset.filter;
      const have = String(value(tb, key));
      if (f.tagName === "SELECT") {
        if (want.startsWith("!")) return have !== want.slice(1);
        return have === want;
      }
      return have.toLowerCase().includes(want.toLowerCase());
    });
  }
  function compare(a, b) {
    if (!sort.key) {
      const r = STATUS_RANK[field(a, "status")] - STATUS_RANK[field(b, "status")];
      return r || Number(a.dataset.pos) - Number(b.dataset.pos);
    }
    let x = value(a, sort.key), y = value(b, sort.key);
    if (sort.key === "status") { x = STATUS_RANK[x]; y = STATUS_RANK[y]; }
    const r = typeof x === "number" ? x - y : String(x).localeCompare(String(y), undefined, { numeric: true, sensitivity: "base" });
    return (r || Number(a.dataset.pos) - Number(b.dataset.pos)) * (r ? sort.dir : 1);
  }
  function apply() {
    const all = bodies();
    let shown = 0;
    all.sort(compare).forEach((tb) => {
      const ok = matches(tb);
      tb.hidden = !ok;
      if (ok) shown++;
      table.insertBefore(tb, document.getElementById("no-match"));
    });
    document.getElementById("no-match").hidden = shown > 0;
    const count = document.getElementById("parts-count");
    if (count) count.textContent = shown === all.length ? `${all.length} parts` : `${shown} of ${all.length} parts`;
    table.querySelectorAll("th[data-sort]").forEach((th) => {
      th.removeAttribute("aria-sort");
      if (th.dataset.sort === sort.key) th.setAttribute("aria-sort", sort.dir > 0 ? "ascending" : "descending");
    });
    // Keep filters in the address so a filtered view can be bookmarked.
    const q = new URLSearchParams();
    filters.forEach((f) => { if (f.value) q.set(f.dataset.filter, f.value); });
    if (sort.key) q.set("sort", (sort.dir < 0 ? "-" : "") + sort.key);
    const open = new URLSearchParams(location.search).get("open");
    if (open) q.set("open", open);
    history.replaceState(null, "", location.pathname + (q.toString() ? "?" + q : "") + location.hash);
  }

  const params = new URLSearchParams(location.search);
  filters.forEach((f) => {
    const v = params.get(f.dataset.filter);
    if (v === null) return;
    if (f.tagName === "SELECT" && ![...f.options].some((o) => o.value === v || o.text === v)) {
      f.add(new Option(v, v));
    }
    f.value = v;
  });
  const s = params.get("sort");
  if (s) sort = { key: s.replace(/^-/, ""), dir: s.startsWith("-") ? -1 : 1 };
  // Preselect the filtered project in the add form.
  const proj = params.get("project"), sel = document.getElementById("add-project");
  if (proj && sel) [...sel.options].forEach((o) => { if (o.text === proj) sel.value = o.value; });

  filters.forEach((f) => f.addEventListener("input", apply));
  table.querySelectorAll("th[data-sort]").forEach((th) => {
    th.addEventListener("click", () => {
      const key = th.dataset.sort;
      if (sort.key !== key) sort = { key, dir: 1 };
      else if (sort.dir === 1) sort.dir = -1;
      else sort = { key: null, dir: 1 };
      apply();
    });
  });
  document.getElementById("clear-filters").addEventListener("click", () => {
    filters.forEach((f) => (f.value = ""));
    sort = { key: null, dir: 1 };
    apply();
  });
  apply();
})();

// "Add price" forms post to the chosen candidate.
document.addEventListener("submit", (ev) => {
  const f = ev.target.closest("form[data-offer-form]");
  if (!f) return;
  f.action = `/candidates/${f.elements.candidate.value}/offers`;
});

// Long text (specs, notes): focusing one opens a tall text box in place,
// floating over the cell so nothing else on the page moves. Leaving it saves;
// Esc puts the old text back.
(function () {
  const LONG = 'input[data-api][data-field="spec"], input[data-api][data-field="notes"], input[data-api][data-field="interchange_note"]';
  let box = null, target = null;

  function close(save) {
    if (!box) return;
    const t = target, b = box;
    box = target = null;
    if (save && b.value !== t.value) {
      t.value = b.value.replace(/\s*\n\s*/g, " ").trim();
      t.dispatchEvent(new Event("change", { bubbles: true }));
    }
    b.remove();
    t.classList.remove("long-open");
  }

  function open(input) {
    target = input;
    const r = input.getBoundingClientRect();
    box = document.createElement("textarea");
    box.className = "long-edit";
    box.value = input.value;
    box.placeholder = input.placeholder || "";
    box.setAttribute("aria-label", input.getAttribute("aria-label") || input.dataset.field);
    box.style.left = (r.left + window.scrollX) + "px";
    box.style.top = (r.top + window.scrollY) + "px";
    box.style.width = Math.max(r.width, 360) + "px";
    document.body.appendChild(box);
    input.classList.add("long-open");
    box.focus();
    box.setSelectionRange(box.value.length, box.value.length);
    box.addEventListener("blur", () => close(true));
    box.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") { ev.preventDefault(); close(false); }
      else if (ev.key === "Enter" && !ev.shiftKey) { ev.preventDefault(); close(true); }
    });
  }

  document.addEventListener("focusin", (ev) => {
    const el = ev.target;
    if (el.matches && el.matches(LONG) && !box) open(el);
  });
})();
