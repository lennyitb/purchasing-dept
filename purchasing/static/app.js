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
    if (el.type === "number") return el.value === "" ? 0 : Number(el.value);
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
    } else if (el.dataset.member) {
      try {
        await send(el.checked ? "PUT" : "DELETE", el.dataset.member);
      } catch (e) { el.checked = !el.checked; }
    }
  });

  document.addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-delete]");
    if (!btn) return;
    if (btn.dataset.confirm && !window.confirm(btn.dataset.confirm)) return;
    try { await send("DELETE", btn.dataset.delete); } catch (e) { return; }
    if (btn.dataset.then) window.location = btn.dataset.then;
    else window.location.reload();
  });
})();
