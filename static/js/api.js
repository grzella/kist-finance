// ---------- STATIC DEMO (GitHub Pages) — GETs come from baked JSON snapshots,
// writes are a friendly no-op. Set by demo/build_demo.py; never true in the real app.
function demoStatic() { return !!window.KIST_STATIC_DEMO; }
function demoSnapshotPath(p) {
  return "demo-data/" + p.replace(/^\//, "").replace(/[^A-Za-z0-9._-]/g, "_") + ".json";
}
let _demoToastAt = 0;
function demoToast(text) {
  if (Date.now() - _demoToastAt < 4000) return;
  _demoToastAt = Date.now();
  let t = document.getElementById("demoToast");
  if (!t) {
    t = document.createElement("div");
    t.id = "demoToast";
    t.style.cssText = "position:fixed;bottom:16px;left:50%;transform:translateX(-50%);" +
      "background:#2c3040;color:#eee;padding:8px 14px;border-radius:8px;z-index:9999;" +
      "font-size:.9em;box-shadow:0 2px 12px rgba(0,0,0,.4)";
    document.body.appendChild(t);
  }
  t.textContent = text || "🔒 Read-only demo — changes aren't saved. Clone the repo to use it for real.";
  t.style.display = "block";
  clearTimeout(t._hid);
  t._hid = setTimeout(() => { t.style.display = "none"; }, 3500);
}

// Busy bar (2 px at the top) — shows the app is working instead of a dead button.
let _inflight = 0;
function _busy(delta) {
  _inflight = Math.max(0, _inflight + delta);
  document.documentElement.classList.toggle("busy", _inflight > 0);
}
const api = {
  async get(path) {
    _busy(1);
    try {
      let r = await fetch(demoStatic() ? demoSnapshotPath(path) : path);
      if (!r.ok && demoStatic() && path.includes("?")) {
        // Static demo bakes one snapshot per endpoint; a parametrised variant (scenario
        // controls, ranges) may be missing — fall back to the base snapshot and say so.
        const base = path.split("?")[0];
        const rb = await fetch(demoSnapshotPath(base));
        if (rb.ok) { demoToast("🔒 Read-only demo — this scenario variant isn't baked, showing the default one."); return await rb.json(); }
      }
      if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
      return await r.json();
    } finally { _busy(-1); }
  },
  async send(method, path, body) {
    _busy(1);
    try { return await this._send(method, path, body); } finally { _busy(-1); }
  },
  async _send(method, path, body) {
    if (demoStatic()) {
      // compute-only POSTs (e.g. overpayment simulations) have baked responses
      const key = ("post_" + path + "__" + JSON.stringify(body === undefined ? "" : body))
        .replace(/^\//, "").replace(/[^A-Za-z0-9._-]/g, "_") + ".json";
      const r = await fetch("demo-data/" + key).catch(() => null);
      if (r && r.ok) return r.json();
      demoToast();
      return { ok: false, demo: true, error: "Read-only demo — changes aren't saved." };
    }
    const r = await fetch(path, {
      method,
      headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
    return r.json();
  },
  post(p, b) { return this.send("POST", p, b); },
  put(p, b) { return this.send("PUT", p, b); },
  del(p) { return this.send("DELETE", p); },
};

const fmt = {
  usd: (v) => v == null ? "—" : new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(v),
  num: (v, d = 2) => v == null ? "—" : Number(v).toLocaleString("pl-PL", { maximumFractionDigits: d }),
  pct: (v, d = 1) => v == null ? "—" : `${Number(v).toFixed(d)}%`,
};

// Grouped money inputs: <input data-num> shows "1 234 567.89", parseNum reads it.
fmt.grouped = (v) => {
  if (v == null || v === "" || isNaN(Number(v))) return "";
  const [int, dec] = Number(v).toFixed(2).replace(/\.00$/, "").split(".");
  // no-break space: a plain one let "€210 000" wrap into two lines in narrow cells
  const g = int.replace(/\B(?=(\d{3})+(?!\d))/g, "\u00a0");
  return dec ? `${g}.${dec}` : g;
};
function parseNum(elOrStr) {
  const s = typeof elOrStr === "string" ? elOrStr : elOrStr.value;
  const v = parseFloat(String(s).replace(/[\s  ]/g, "").replace(",", "."));
  return isNaN(v) ? NaN : v;
}
document.addEventListener("blur", (e) => {
  const el = e.target;
  if (el.matches && el.matches("input[data-num]")) {
    const v = parseNum(el);
    el.value = isNaN(v) ? "" : fmt.grouped(v);
  }
}, true);

// "analysis may be stale" banner: the snapshot has as_of, and source data changed later.
function analysisStaleBanner(a) {
  if (!a || !a.stale) return "";
  return `<div class="mt" style="padding:8px 12px;border-radius:8px;background:rgba(242,199,79,.12);font-size:.88em">
    ⚠️ This analysis is from <b>${esc(a.stale.as_of)}</b>, and the data (RSU, loans, wealth, expenses) changed on <b>${a.stale.data_changed_at}</b> —
    the numbers may be out of date.
    ${a.key ? `<button class="primary" data-refresh-key="${esc(a.key)}" data-as-of="${esc(a.stale.as_of)}" data-changed="${esc(a.stale.data_changed_at)}" style="margin-left:6px">Copy refresh request</button>` : "Ask for a refresh."}</div>`;
}

// The app cannot rerun an analysis written by an assistant session, so the button hands that session a ready request.
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-refresh-key]");
  if (!b) return;
  const k = b.dataset.refreshKey;
  const text = `Refresh the analysis ${k} in kist (version from ${b.dataset.asOf}, data changed on ${b.dataset.changed}): read the current version, `
    + `recompute it on the current data and save it under the same key with PUT /api/settings; keep the old version under ${k}_${b.dataset.asOf}.`;
  let copied = false;
  try { await navigator.clipboard.writeText(text); copied = true; } catch (_) { /* clipboard permission denied */ }
  b.outerHTML = copied ? "<span>Request copied to the clipboard.</span>" : `<span>Request: <code>${esc(text)}</code></span>`;
});

// HTML-escape any value before it goes into innerHTML. Use for free-text and
// especially anything from an external source (e.g. market data synced from
// Supabase) so a crafted string can't inject markup. Numbers/computed values
// don't need it. (The CSP already blocks script execution as a second layer.)
// A long analysis paragraph (LLMs write walls of text) → short 2-sentence paragraphs and "- " lists.
// The author may split with a blank line; then we split only there.
function paras(text, maxChars = 320) {
  const t = String(text || "").trim();
  if (!t) return "";
  const blocks = t.includes("\n\n") ? t.split(/\n{2,}/) : [t];
  const out = [];
  blocks.forEach((b) => {
    const lines = b.split("\n");
    if (lines.length > 1 && lines.every((l) => /^\s*[-•]\s/.test(l))) {
      out.push(`<ul style="margin:0 0 .6em;padding-left:18px">${lines.map((l) => `<li>${esc(l.replace(/^\s*[-•]\s/, ""))}</li>`).join("")}</ul>`);
      return;
    }
    if (b.length <= maxChars) { out.push(`<p style="margin:0 0 .6em">${esc(b)}</p>`); return; }
    // A sentence ends at a full stop followed by a capital letter: abbreviations such as "approx. 5"
    // or "k./yr" are not sentence ends, and the old match() silently dropped text it could not fit.
    const sents = b.split(/(?<=[.!?])\s+(?=[\p{Lu}\p{Ps}"])/u).map((x) => x + " ");
    let cur = "";
    sents.forEach((sn) => {
      if (cur && (cur.length + sn.length > maxChars || (cur.match(/[.!?]/g) || []).length >= 2)) { out.push(`<p style="margin:0 0 .6em">${esc(cur.trim())}</p>`); cur = ""; }
      cur += sn;
    });
    if (cur.trim()) out.push(`<p style="margin:0 0 .6em">${esc(cur.trim())}</p>`);
  });
  return out.join("");
}

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// Numbers from an AI answer that are not in your data (the unsourced_numbers field) get their own
// card, shared by questions (ask.js) and the recommendation opinion (recs.js), so the answer text stays clean.
function unsourcedCard(nums) {
  if (!nums || !nums.length) return "";
  return `<div class="card mt" style="border-left:3px solid var(--warn);margin-bottom:0;font-size:.85em">
    <span class="warn">⚠️ Numbers not found in your data</span> <span class="muted">(computed, rounded or made up, check them):</span>
    ${nums.slice(0, 6).map((n) => `<code>${esc(n)}</code>`).join(", ")}</div>`;
}

// The sources field (rag.context_with_sources) says which chunks the model relied on, so the answer
// can be checked. Collapsed, because it is evidence to look at, not content. A ref is a lesson id,
// a note path or an item name, not a URL, hence no links; everything goes through esc(), because
// RAG chunks can be external or written by the model.
function sourcesCard(sources) {
  const list = Array.isArray(sources) ? sources.filter((s) => s && typeof s === "object") : [];
  if (!list.length) return "";
  const more = list.length > 8 ? `<li class="muted">and ${list.length - 8} more</li>` : "";
  return `<details class="card mt" style="margin-bottom:0;font-size:.85em">
    <summary class="muted">📎 Sources (${list.length})</summary>
    <ul style="margin:6px 0 0;padding-left:18px">${list.slice(0, 8).map((s) =>
      `<li>${[esc(s.source), esc(s.ref), esc(s.date)].filter(Boolean).join(" · ")}</li>`).join("")}${more}</ul></details>`;
}

// href-context guard: only http(s), a root-relative path, or an anchor pass through.
// A javascript:/data:/other scheme (an LLM or external URL) → empty string. The result
// still goes through esc() for the attribute quote; this is the second layer on the scheme.
function safeUrl(u) {
  const s = String(u == null ? "" : u).trim();
  if (/^https?:\/\//i.test(s)) return s;
  if (s === "/" || /^\/[^/]/.test(s) || s.startsWith("#") || s.startsWith("./")) return s;
  return "";
}

// ---------- collapsible explanations: short label, details on click ----------
function help(html, label = "ℹ️ how to read this") {
  return `<details class="help"><summary>${label}</summary><div>${html}</div></details>`;
}

// ---------- optional research as JSON: copy the AI prompt, paste the answer, save it into /api/settings[key] ----------
function aiJsonBox(key, prompt) {
  return `<details class="mt"><summary><b>➕ Fill it now</b> (paste JSON from any AI assistant)</summary>
    <div class="muted mt" style="font-size:.85em">1) Click <b>Copy AI prompt</b> and paste it into any assistant (ChatGPT, Claude, the local model…). 2) Paste the JSON it returns below. 3) Save.</div>
    <div class="row mt" style="gap:8px">
      <button data-copyprompt="${esc(prompt)}">📋 Copy AI prompt</button>
      <span class="muted" data-copied style="font-size:.8em"></span>
    </div>
    <textarea data-paste rows="5" class="mt" style="width:100%" placeholder='{"headline": "...", ...}'></textarea>
    <button class="primary mt" data-savejson="${key}">Save</button>
  </details>`;
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest && e.target.closest("[data-copyprompt],[data-savejson]");
  if (!b) return;
  const box = b.closest("details");
  if (b.dataset.copyprompt) {
    await navigator.clipboard.writeText(b.dataset.copyprompt);
    box.querySelector("[data-copied]").textContent = "copied ✓";
    return;
  }
  const raw = box.querySelector("[data-paste]").value.trim();
  try { JSON.parse(raw); } catch (err) { alert("That is not valid JSON: " + err.message); return; }
  await api.put("/api/settings", { [b.dataset.savejson]: raw });
  route();
});

// Control Center sub-navigation, shared by #control, #reminders and #data.
function ctrlTabs(active) {
  return `<div class="row" style="gap:8px;margin-bottom:12px">${[["control", "🛠️ Automation &amp; health"], ["reminders", "🔔 Reminders"], ["data", "📊 Data in the app"], ["ai", "🎓 AI improvement"]]
    .map(([v, label]) => `<a href="#${v}" class="pill${v === active ? " active" : ""}">${label}</a>`).join("")}</div>`;
}

// ---------- inline editing (instead of prompt()): Enter saves, Esc cancels ----------
function inlineEdit(anchor, { value = "", placeholder = "", onSave }) {
  if (!anchor || anchor.querySelector(".inline-edit")) return;
  const prev = anchor.innerHTML;
  const wrap = document.createElement("span");
  wrap.className = "inline-edit";
  wrap.innerHTML = `<input type="text" inputmode="decimal" aria-label="new value"
      value="${esc(value === "" || value == null ? "" : fmt.grouped(value))}" placeholder="${esc(placeholder)}">
    <button class="primary" data-ok title="Save (Enter)">OK</button><button data-cancel title="Cancel (Esc)">✕</button>`;
  anchor.innerHTML = "";
  anchor.appendChild(wrap);
  const input = wrap.querySelector("input");
  const cancel = () => { anchor.innerHTML = prev; };
  const save = async () => {
    const v = parseNum(input.value);
    if (isNaN(v)) { input.classList.add("invalid"); input.focus(); return; }
    wrap.querySelectorAll("input,button").forEach((x) => { x.disabled = true; });
    try { await onSave(v); } catch (e) { cancel(); alert("Not saved: " + e.message); }
  };
  wrap.querySelector("[data-ok]").addEventListener("click", save);
  wrap.querySelector("[data-cancel]").addEventListener("click", cancel);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); save(); } else if (e.key === "Escape") cancel();
  });
  input.focus();
  input.select();
}

// ---------- THEME: dark by default, light on toggle (localStorage "theme", ?theme=light for screenshots) ----------
function themeGet() {
  const q = /[?&#]theme=(light|dark)\b/.exec(location.search + location.hash);
  if (q) return q[1];
  try { const t = localStorage.getItem("theme"); if (t === "light" || t === "dark") return t; } catch (e) { /* noop */ }
  return "dark";
}
function applyTheme(t) {
  document.documentElement.dataset.theme = t;
  if (typeof applyChartTheme === "function") applyChartTheme(t);
}
function themeSet(t) {
  try { localStorage.setItem("theme", t); } catch (e) { /* noop */ }
  applyTheme(t);
  if (typeof route === "function") route();   // charts must be redrawn in the new colours
}

// ---------- DEMO MODE — masks amounts with a 0-1 pattern (for screenshots) ----------
function demoOn() {
  if (/[?&#](demo|test)\b/.test(location.search + location.hash)) return true;
  return localStorage.getItem("demoMode") === "1";
}
function toggleDemo(on) {
  localStorage.setItem("demoMode", on ? "1" : "0");
  location.reload();
}

function _mask01(digits) {  // "01010" in groups of 3, one char per digit
  const d = Math.max(1, digits);
  return "01".repeat(d).slice(0, d).replace(/\B(?=(\d{3})+(?!\d))/g, " ");
}
function _maskInt(v) { return _mask01(String(Math.floor(Math.abs(Number(v) || 0))).length); }
function _maskDec(n) { return n > 0 ? "01".repeat(Math.ceil(n / 2)).slice(0, n) : ""; }
(function wrapDemo() {
  const o = { usd: fmt.usd, num: fmt.num, pct: fmt.pct, grouped: fmt.grouped };
  const _CURSYM = { PLN: ["", " zł"], EUR: ["€", ""], USD: ["$", ""], GBP: ["£", ""], CHF: ["", " CHF"] };
  fmt.money = (v) => {
    if (v == null) return "—";
    const [pre, suf] = _CURSYM[window.APP_CURRENCY || "PLN"] || _CURSYM.PLN;
    const body = demoOn() ? _maskInt(v) : fmt.grouped(Math.round(v));
    return pre + body + suf;
  };
  fmt.pln = fmt.money;  // legacy alias — every view formats through the configured currency
  fmt.usd = (v) => v == null ? "—" : (demoOn() ? "$" + _maskInt(v) + "." + _maskDec(2) : o.usd(v));
  fmt.num = (v, d = 2) => v == null ? "—" : (demoOn() ? _maskInt(v) + (d > 0 ? "," + _maskDec(d) : "") : o.num(v, d));
  fmt.pct = (v, d = 1) => v == null ? "—" : (demoOn() ? _maskInt(v) + (d > 0 ? "," + _maskDec(d) : "") + "%" : o.pct(v, d));
  fmt.grouped = (v) => (v == null || v === "" || isNaN(Number(v))) ? "" : (demoOn() ? _maskInt(v) : o.grouped(v));
})();

// <canvas> cannot resolve CSS variables (a "var(--pos)" fill silently paints black), so
// applyChartTheme() copies the current theme's values from :root in app.css into
// TOKENS/CHART_COLORS (const object/array — mutating the contents is fine).
const TOKENS = {};
const CHART_COLORS = [];
const CAT_COLORS = [];
// Charts in the same "voice" as the rest of the UI: thin grids, no axis borders, 2px lines,
// no points, point-style legend. Set once, globally — views need not repeat it.
if (window.Chart) {
  Chart.defaults.font.family = 'system-ui, -apple-system, "Segoe UI", sans-serif';
  Chart.defaults.font.size = 11.5;
  Chart.defaults.elements.line.borderWidth = 2;
  Chart.defaults.elements.line.tension = 0.3;
  Chart.defaults.elements.point.radius = 0;
  Chart.defaults.elements.point.hitRadius = 8;
  Chart.defaults.elements.bar.borderRadius = 4;
  // Legend: fixed marker size (boxHeight), otherwise the font-sized circle overlapped the
  // text; lines get a stroke with the same dash as on the chart, everything else a solid
  // marker (hollow circles from backgroundColor "transparent" were unreadable).
  // Chart.js ignores lineDash for the "line" point style: a dashed series (a forecast) got the same
  // solid swatch as the solid one, so the dashed swatch is drawn on a small canvas instead.
  const dashSwatch = (color, dash) => {
    const c = document.createElement("canvas");
    c.width = 20; c.height = 8;
    const g = c.getContext("2d");
    g.strokeStyle = color; g.lineWidth = 2.5; g.setLineDash(dash);
    g.beginPath(); g.moveTo(0, 4); g.lineTo(20, 4); g.stroke();
    return c;
  };
  const legendLabels = Chart.defaults.plugins.legend.labels;
  const baseLabels = legendLabels.generateLabels;
  Object.assign(legendLabels, {
    usePointStyle: true, boxWidth: 8, boxHeight: 8, pointStyleWidth: 20, padding: 18,
    font: { size: 12 },
    generateLabels: (chart) => baseLabels(chart).map((l) => {
      const ds = chart.data.datasets[l.datasetIndex] || {};
      const isLine = (ds.type || chart.config.type) === "line";
      const solid = (c) => typeof c === "string" && c !== "transparent" && !/,\s*0\)$/.test(c);
      const color = isLine ? (solid(l.strokeStyle) ? l.strokeStyle : l.fillStyle)
                           : (solid(l.fillStyle) ? l.fillStyle : l.strokeStyle);
      return isLine
        ? { ...l, pointStyle: ds.borderDash && ds.borderDash.length ? dashSwatch(color, ds.borderDash) : "line",
            strokeStyle: color, fillStyle: color, lineWidth: 2.5 }
        : { ...l, pointStyle: "rectRounded", fillStyle: color, strokeStyle: color, lineWidth: 0, lineDash: [] };
    }),
  });
  Chart.defaults.plugins.legend.align = "start";
  // doughnut/pie have their own legend generator: width 20 turned circles into ovals there
  ["doughnut", "pie", "polarArea"].forEach((t) => Object.assign(Chart.overrides[t].plugins.legend.labels, { pointStyleWidth: 8 }));
  Chart.defaults.plugins.tooltip.borderWidth = 1;
  Chart.defaults.plugins.tooltip.cornerRadius = 8;
  Chart.defaults.plugins.tooltip.padding = 10;
  Chart.defaults.scale.grid.drawBorder = false;
  Chart.defaults.scale.border = { display: false };
  Chart.defaults.scale.ticks.padding = 6;
  // Chart height lives in CSS (.chartbox) instead of a private Chart.js field; on a narrow screen date labels lie flat.
  if (matchMedia("(max-width: 600px)").matches) Chart.defaults.scale.ticks.maxRotation = 0;
}

function applyChartTheme(t) {
  const css = getComputedStyle(document.documentElement);
  const v = (name) => css.getPropertyValue("--" + name).trim();
  const dark = t !== "light", ink = dark ? "255,255,255" : "15,23,42";  // hairline tints, no CSS var
  ["pos", "neg", "warn", "accent", "violet", "amber", "muted", "text"].forEach((k) => { TOKENS[k] = v(k); });
  TOKENS.empty = `rgba(${ink},0.08)`;
  CHART_COLORS.splice(0, CHART_COLORS.length, ...["blue", "pos", "teal", "neg", "violet", "teal", "pink", "muted"].map(v));
  // categories are not states: no yellow or red, which mean a problem on charts
  CAT_COLORS.splice(0, CAT_COLORS.length, ...["blue", "teal", "violet", "pos", "pink"].map(v));
  if (!window.Chart) return;
  Chart.defaults.color = TOKENS.muted;
  Chart.defaults.plugins.legend.labels.color = TOKENS.text;  // muted was too faint on dark
  Chart.defaults.borderColor = `rgba(${ink},${dark ? 0.06 : 0.08})`;
  Chart.defaults.scale.grid.color = `rgba(${ink},${dark ? 0.05 : 0.07})`;
  Chart.defaults.plugins.tooltip.backgroundColor = v(dark ? "panel2" : "panel");
  Chart.defaults.plugins.tooltip.titleColor = Chart.defaults.plugins.tooltip.bodyColor = TOKENS.text;
  Chart.defaults.plugins.tooltip.borderColor = `rgba(${ink},${dark ? 0.08 : 0.12})`;
  Chart.defaults.elements.arc.borderColor = v("panel");  // slices are separated by the tile background, not a white outline
}
applyTheme(themeGet());
