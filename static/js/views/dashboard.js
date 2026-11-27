async function renderDashboard(el) {
  const modules = await appCfg();
  const bizOn = !modules.enabled_views || modules.enabled_views.includes("business");
  const [sum, w, nw, rec, xtb, gs, biz, bizMkt] = await Promise.all([
    api.get("/api/dashboard/summary"),
    api.get("/api/wealth/summary"),
    api.get("/api/dashboard/net-worth-history"),
    api.get("/api/recommendation"),
    api.get("/api/recommendation/xtb"),
    api.get("/api/goal-scenarios"),
    api.get("/api/business").catch(() => null),
    api.get("/api/business/marketing").catch(() => ({ error: 1 })),
  ]);
  const fresh = await api.get("/api/freshness").catch(() => null);
  // thresholds and definitions from the Ratios view, so a tile says whether a number is good
  const [met, cfg] = await Promise.all([api.get("/api/metrics").catch(() => null), api.get("/api/settings").catch(() => ({}))]);
  const metric = (k) => met && met.current.items.find((i) => i.key === k);
  const verdict = (i) => i && i.value != null && i.light !== "grey"
    ? `<span class="verdict ${i.light}">● ${{ green: "on target", amber: "needs work", red: "off target" }[i.light]} · target ${esc(i.target)}</span>` : "";
  const sr = metric("savings_rate_pct"), cushion = metric("cushion_months");

  // a recommendation with a recorded outcome (done/rejected/outdated) is already decided
  const openRecs = rec.items.filter((r) => !r.outcome);
  // wealth trend: the main tile needs it for the change since last month
  const wTrend = (w.trend || []).filter((t) => t.total);
  const nwByMonth = {};
  nw.forEach((s2) => { nwByMonth[(s2.date || "").slice(0, 7)] = s2.net_worth; });
  const months = [...new Set([...wTrend.map((t) => t.month), ...Object.keys(nwByMonth)])].sort();
  const wByMonth = {};
  wTrend.forEach((t) => { wByMonth[t.month] = t.total; });
  const nwMonths = months.filter((m) => nwByMonth[m] != null);
  const nwDelta = nwMonths.length > 1 ? nwByMonth[nwMonths.at(-1)] - nwByMonth[nwMonths.at(-2)] : null;

  const otherCosts = (sum.planned_costs || 0) - (sum.planned_essential || 0);
  // where income goes and what is left; a negative surplus gets no segment on the bar
  const split = sum.planned_income ? [
    { l: "essential", v: sum.planned_essential || 0, c: TOKENS.muted },
    { l: "other costs", v: otherCosts, c: CHART_COLORS[5] },
    { l: "surplus", v: sum.planned_surplus, c: TOKENS.pos },
  ].filter((x) => x.v > 0) : [];
  const cats = ((sum.planned_categories && sum.planned_categories.length)
    ? sum.planned_categories : sum.expenses_by_category).slice().sort((x, y) => y.total - x.total);
  const catTotal = cats.reduce((t, c) => t + c.total, 0) || 1;
  // categories are not states: no yellow or red, which mean a problem on charts
  const CAT = [CHART_COLORS[0], CHART_COLORS[2], CHART_COLORS[4], CHART_COLORS[1], CHART_COLORS[6]];
  const catTop = cats.slice(0, 5).map((c, i) => ({ ...c, color: CAT[i] }));
  const catRest = cats.slice(5).reduce((t, c) => t + c.total, 0);
  if (catRest > 0) catTop.push({ category: "Other", total: catRest, color: TOKENS.muted });
  catTop.forEach((c) => { c.pct = Math.round(c.total / catTotal * 100); });
  const base = gs.goal && gs.scenarios && gs.scenarios[0];
  const bizRec = biz && !bizMkt.error && bizMkt.weeks.length ? bizMkt.weeks[0] : null;
  const bizMonth = biz ? (biz.current.revenue || 0) - (biz.current.costs || 0) : 0;

  // Today tiles: each has an id, a name in the Customize panel and its content; the layout (order and
  // which ones show) lives in the dashboard_tiles setting, no setting = DEFAULT_TILES.
  const TILES = [
    { id: "hero", name: "Net worth and chart", html: () => `<a class="tile t-hero" href="#wealth">
        <span class="label">Net worth</span>
        <span class="big">${fmt.pln(sum.net_worth)}</span>
        ${nwDelta != null ? `<span class="${nwDelta >= 0 ? "pos" : "neg"}">${nwDelta >= 0 ? "+" : "−"}${fmt.pln(Math.abs(nwDelta))} since last month</span>` : ""}
        <span class="muted" style="font-size:13.5px">cash ${fmt.pln(sum.cash_total)} · investments ${fmt.pln(sum.investments_total)} · loans −${fmt.pln(sum.loans_total ?? sum.debt_total)}${sum.tax_reserve ? ` · <span title="${esc(sum.tax_reserve_note || "")}">tax reserve −${fmt.pln(sum.tax_reserve)}</span>` : ""}</span>
        <span class="legend" style="margin-top:4px"><span><i style="width:14px;height:3px;border-radius:2px;vertical-align:middle;background:var(--blue)"></i>net (after loans)</span><span><i style="width:14px;height:0;border-radius:0;vertical-align:middle;border-top:2px dashed var(--muted)"></i>assets (before loans)</span></span>
        <div class="chart"><canvas id="trendChart"></canvas></div>
      </a>` },
    { id: "surplus", name: "Surplus and where income goes", html: () => `<a class="tile" href="#cashflow">
        <span class="label">Surplus / mo</span>
        <span class="big ${sum.planned_surplus > 0 ? "pos" : "warn"}">${fmt.pln(sum.planned_surplus)}</span>
        ${sr && sr.value != null ? `<span>savings rate <b>${fmt.pct(sr.value, 0)}</b> ${verdict(sr)}</span>` : ""}
        ${split.length ? `<span class="stack" aria-hidden="true">${split.map((x) => `<span style="flex:${x.v};background:${x.c}"></span>`).join("")}</span>
        <span class="legend" style="flex-direction:column">${split.map((x) => `<span><i style="background:${x.c}"></i>${x.l} ${fmt.pln(x.v)}</span>`).join("")}</span>` : ""}
        <span class="sub">out of income ${fmt.pln(sum.planned_income)}; Sep bonus and RSU vests (Feb/May/Aug/Nov) come on top</span>
      </a>` },
    { id: "decisions", name: "To decide", html: () => `<div class="tile t-tall t-dec">
        <span class="label">To decide · ${openRecs.length}</span>
        ${openRecs.length ? openRecs.slice(0, 3).map((r) => `<a href="#recs"><b>${esc(r.title || r.text)}</b><br><span class="badge">${esc(r.area)}</span></a>`).join("")
          : `<span class="muted">${rec.items.length ? "Every recommendation already has an outcome." : esc(rec.headline || "")}</span>`}
        ${openRecs.length > 3 ? `<a href="#recs" class="muted" style="margin-top:auto">and ${openRecs.length - 3} more →</a>` : ""}
      </div>` },
    { id: "cushion", name: "Cushion with a target bar", html: () => `<a class="tile" href="#metrics">
        <span class="label">Cushion: months of essential costs and loan payments covered</span>
        <span class="big">${cushion && cushion.value != null ? fmt.num(cushion.value, 1) : "—"} <small>mo</small></span>
        ${verdict(cushion)}
        ${cushion && cushion.value != null ? (() => {
          // scale up to 12 months, or further when the cushion is bigger; the tick is the Ratios target
          const max = Math.max(12, Math.ceil(cushion.value)), goal = 6;
          const col = { green: "var(--pos)", amber: "var(--warn)", red: "var(--neg)" }[cushion.light] || "var(--text)";
          return `<span class="gauge" aria-hidden="true"><span class="meter"><span style="width:${Math.min(100, cushion.value / max * 100)}%;background:${col}"></span></span>
            <i style="left:${goal / max * 100}%"></i></span>
            <span class="scale"><span>0</span><span style="left:${goal / max * 100}%">target ${goal} mo</span><span>${max} mo</span></span>`;
        })() : ""}
        <span class="sub">${esc(cushion ? cushion.note : "")}</span>
      </a>` },
    { id: "categories", name: "Costs by category", html: () => catTop.length ? `<a class="tile t-wide" href="#expenses">
        <span class="label">Monthly costs by category${sum.planned_categories && sum.planned_categories.length ? " (fixed plan)" : ""}</span>
        <span class="stack" aria-hidden="true">${catTop.map((c) => `<span style="flex:${c.total};background:${c.color}">${c.pct >= 8 ? c.pct + "%" : ""}</span>`).join("")}</span>
        <span class="legend">${catTop.map((c) => `<span title="${esc(c.category)}"><i style="background:${c.color}"></i><b>${c.pct}%</b> ${esc(c.category)}</span>`).join("")}</span>
      </a>` : "" },
    { id: "goal", name: "Goal and pace", html: () => gs.goal ? `<a class="tile" href="#goals">
        <span class="label">Goal: ${esc(gs.goal)}</span>
        <span class="big">${base && base.eta ? esc(base.eta) : "—"}</span>
        <span class="sub">${fmt.pln(gs.target_remaining)} to go · planned pace ${fmt.pln(gs.monthly_savings)}/mo
          (surplus ${fmt.pln(gs.base_savings)} + bonus and RSU ${fmt.pln(gs.monthly_savings - gs.base_savings)}), not measured</span>
      </a>` : "" },
    { id: "business", name: "Business", html: () => bizOn && biz ? `<a class="tile" href="#business">
        <span class="label">Business, result since launch</span>
        <span class="big ${biz.total_result >= 0 ? "pos" : "neg"}">${fmt.pln(biz.total_result)}</span>
        <span class="sub">This month it ${bizMonth >= 0 ? "earned" : "cost"} ${fmt.pln(Math.abs(bizMonth))}, ${fmt.pln(Math.abs(biz.total_cost))} put in so far.${bizRec
          ? ` Ads took €${fmt.num(bizRec.spend_eur, 0)} last week${bizRec.recommendation ? "; a recommendation is waiting in Business" : ""}.` : ""}</span>
      </a>` : "" },
  ];
  // every indicator from the Ratios view can be added as its own tile, with its verdict and target
  ((met && met.current.items) || []).forEach((i) => TILES.push({ id: "m:" + i.key, name: "Ratio: " + i.label, html: () =>
    `<a class="tile" href="#metrics">
      <span class="label">${esc(i.label)}</span>
      <span class="big ${{ green: "pos", amber: "warn", red: "neg" }[i.light] || ""}">${i.value == null ? "—" : i.unit === "%" ? fmt.pct(i.value, 1) : fmt.num(i.value, 1) + " <small>" + esc(i.unit) + "</small>"}</span>
      ${verdict(i)}
      <span class="sub">${esc(i.note)}</span>
    </a>` }));
  const DEFAULT_TILES = ["hero", "surplus", "decisions", "cushion", "categories", "goal", "business"];
  const byId = Object.fromEntries(TILES.map((t) => [t.id, t]));
  // the static demo is read-only on the server side, so a visitor's layout lives in this browser
  const saved = demoStatic() ? JSON.parse(localStorage.getItem("dashboardTiles") || "null") : cfg.dashboard_tiles;
  const layout = (Array.isArray(saved) ? saved : DEFAULT_TILES).filter((id) => byId[id]);

  el.innerHTML = `
    <div class="row" style="justify-content:space-between;align-items:baseline">
      <h2>Today <span class="muted" style="font-weight:500;font-size:.6em">${sum.month}</span></h2>
      <button id="dashCustomize">Customize tiles</button>
    </div>
    <div class="card" id="dashCfg" hidden style="margin-bottom:16px"></div>
    <div class="bento">
      ${layout.map((id) => byId[id].html()).join("")}
    </div>
    ${fresh && !fresh.complete ? `<details class="card mt">
      <summary class="row" style="align-items:center;gap:10px">
        <b>📋 ${fresh.month}: ${fresh.due.length} item${fresh.due.length === 1 ? "" : "s"} to refresh (~${fresh.total_minutes} min)</b>
        <span class="muted" style="flex:1">${fresh.due.slice(0, 4).map((e) => esc(e.label.split(":")[0])).join(" · ")}${fresh.due.length > 4 ? " · …" : ""}</span>
        <span class="pill active">Update →</span>
      </summary>
      <div class="mt">
        ${[...fresh.due, ...fresh.ok.filter((e) => e.always_show)].map((e) => `<div class="row mt" style="align-items:center;gap:8px" data-fresh-row>
          <span style="flex:1">${esc(e.label)} <span class="muted">(${e.cadence}${e.last ? ", last " + e.last : ", never"})</span></span>
          ${e.action.type === "biz_month"
            ? `<input type="text" inputmode="decimal" placeholder="revenue" data-fresh-biz="revenue" style="width:100px">
               <input type="text" inputmode="decimal" placeholder="costs" data-fresh-biz="cost" style="width:100px">`
            : `<input type="text" inputmode="decimal" placeholder="${e.value_hint != null ? e.value_hint : (e.action.type === "rsu_shares" ? "share count" : "value")}" data-fresh-act="${e.action.type}" data-fresh-id="${e.action.item_id || e.action.goal_id || e.action.debt_id || ""}" style="width:130px"> <span class="muted">${e.action.type === "rsu_shares" ? "shares" : (e.currency || "")}</span>`}
        </div>`).join("")}
        <div class="row mt" style="gap:8px;align-items:center">
          <button class="primary" id="freshSave">Save entered values</button>
          <span class="muted">Empty fields are skipped — enter only what changed.</span>
        </div>
      </div>
    </details>` : fresh && fresh.complete ? `<div class="muted" style="margin:4px 0 8px">✅ ${fresh.month}: data complete — next ritual in a month.</div>` : ""}
    ${xtb.headline ? `<details class="card mt">
      <summary><b>📈 brokerage (${fmt.pln(xtb.facts.total)}):</b>
        ${esc(xtb.headline.length > 120 ? xtb.headline.slice(0, 120) + "…" : xtb.headline)}
        <span class="muted">(expand)</span></summary>
      <ul class="muted mt" style="padding-left:18px">
        ${xtb.items.map((r) => `<li class="mt"><b>[${r.area}]</b> ${esc(r.text)}</li>`).join("")}
      </ul>
      <div class="muted mt">Themes: ${Object.entries(xtb.facts.themes).map(([k, v]) => `${esc(k)} ${v}%`).join(" · ")}</div>
    </details>` : ""}
    ${gs.goal ? `<details class="card mt">
      <summary><b>${esc(gs.goal)}: scenarios to reach the goal</b> <span class="muted">(${fmt.pln(gs.target_remaining)} to go, pace ${fmt.pln(gs.monthly_savings)}/mo)</span></summary>
      ${gs.extras ? `<div class="muted mt">Total pace = base savings ${fmt.pln(gs.base_savings)} + annual bonus ${fmt.pln(gs.extras.bonus_net)}/12 + RSU vests ${fmt.pln(gs.extras.rsu_annual)}/12 (${gs.extras.pct_to_goal}% of surplus toward the goal)</div>` : ""}
      <table class="mt"><thead><tr><th>Scenario</th><th>Goal reached</th><th>Time</th><th>Loan paid off</th><th>Interest saved</th></tr></thead>
      <tbody>${gs.scenarios.map((sc) => `<tr>
        <td>${sc.label}</td>
        <td>${sc.eta || "—"}</td>
        <td>${sc.years ? sc.years + " yrs" : "—"}</td>
        <td>${sc.payoff_month ? "after " + sc.payoff_month + " mo" : "—"}</td>
        <td class="pos">${sc.interest_saved != null ? fmt.pln(sc.interest_saved) : "—"}</td>
      </tr>`).join("")}</tbody></table>
      ${help(`Month-by-month simulation: in the overpayment scenarios all free funds go into the loan first
        (effective interest rate); after payoff the freed installment + insurance feed the goal.`, "how it is computed")}
    </details>` : ""}
`;

  // history longer than a year: quarter labels (Q1 26), shorter: months (Nov 26)
  const quarterly = months.length > 12;
  const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const periodLabel = (ym) => {
    const [y, m] = (ym || "").split("-").map(Number);
    if (!m) return "";
    if (quarterly) return m % 3 === 1 ? `Q${(m + 2) / 3} ${String(y).slice(2)}` : null;
    return `${MON[m - 1]} ${String(y).slice(2)}`;
  };
  // short axis labels: 2.6M / 850k; full amounts are in the tooltip
  const compact = (v) => Math.abs(v) >= 1e6 ? (v / 1e6).toFixed(1) + "M"
    : Math.abs(v) >= 1e3 ? Math.round(v / 1e3) + "k" : String(v);
  if (document.getElementById("trendChart")) trackChart(new Chart(document.getElementById("trendChart"), {
    type: "line",
    data: {
      labels: months,
      datasets: [
        { label: "Net (after loans)", data: months.map((m) => nwByMonth[m] ?? null), borderColor: TOKENS.accent,
          backgroundColor: TOKENS.accent + "1f", fill: "start", borderWidth: 2.5, spanGaps: true },
        { label: "Assets", data: months.map((m) => wByMonth[m] ?? null), borderColor: TOKENS.muted,
          backgroundColor: "transparent", borderWidth: 1.5, borderDash: [4, 4], spanGaps: true },
      ],
    },
    // the tile shows the shape of the trend with labelled periods; amounts are in the tile header and tooltip
    options: { maintainAspectRatio: false, layout: { padding: { left: 12, right: 12 } },
      plugins: { legend: { display: false } },
      scales: { y: { position: "right", grid: { color: TOKENS.empty }, ticks: { maxTicksLimit: 4, callback: compact } },
        x: { grid: { display: true, drawTicks: false }, ticks: { autoSkip: !quarterly, maxRotation: 0, padding: 8,
          callback: (_, i) => periodLabel(months[i]) } } } },
  }));

  // "Customize tiles" panel: enabled tiles in layout order, disabled ones below; saved in settings
  const cfgBox = el.querySelector("#dashCfg");
  let draft = null;
  const paintCfg = () => {
    const rows = [...draft, ...TILES.map((t) => t.id).filter((id) => !draft.includes(id))];
    cfgBox.innerHTML = `<h3>Tiles on the Today page</h3>
      <div class="muted" style="margin-bottom:10px">Tick what you want to see and set the order with the arrows. Ratios carry their verdict and target from the Ratios view.</div>
      ${rows.map((id) => { const on = draft.includes(id), k = draft.indexOf(id);
        return `<div class="row" style="padding:6px 0;border-bottom:1px solid var(--hairline)">
          <label style="flex:1;display:flex;gap:10px;align-items:center;color:var(--text)"><input type="checkbox" data-tile="${id}" ${on ? "checked" : ""}> ${esc(byId[id].name)}</label>
          ${on ? `<button data-up="${id}" ${k === 0 ? "disabled" : ""} aria-label="Move up">↑</button>
            <button data-down="${id}" ${k === draft.length - 1 ? "disabled" : ""} aria-label="Move down">↓</button>` : ""}
        </div>`; }).join("")}
      <div class="row mt"><button class="primary" id="cfgSave">Save layout</button>
        <button id="cfgReset">Restore default</button><button id="cfgCancel">Cancel</button></div>`;
  };
  el.querySelector("#dashCustomize").addEventListener("click", () => {
    if (!cfgBox.hidden) { cfgBox.hidden = true; return; }
    draft = layout.slice(); paintCfg(); cfgBox.hidden = false;
  });
  cfgBox.addEventListener("click", async (e) => {
    const b = e.target.closest("button"), id = b && (b.dataset.up || b.dataset.down);
    if (id) {
      const i = draft.indexOf(id), j = b.dataset.up ? i - 1 : i + 1;
      [draft[i], draft[j]] = [draft[j], draft[i]]; paintCfg();
    } else if (b && b.id === "cfgReset") { draft = DEFAULT_TILES.filter((x) => byId[x]); paintCfg(); }
    else if (b && b.id === "cfgCancel") cfgBox.hidden = true;
    else if (b && b.id === "cfgSave") {
      b.disabled = true;
      if (demoStatic()) localStorage.setItem("dashboardTiles", JSON.stringify(draft));
      else await api.put("/api/settings", { dashboard_tiles: JSON.stringify(draft) });
      route();
    }
  });
  cfgBox.addEventListener("change", (e) => {
    const id = e.target.dataset.tile;
    if (!id) return;
    draft = e.target.checked ? [...draft, id] : draft.filter((x) => x !== id);
    paintCfg();
  });

  // freshness guided flow: save entered values, reload the view
  const fs = el.querySelector("#freshSave");
  if (fs) fs.addEventListener("click", async () => {
    const acts = [...el.querySelectorAll("[data-fresh-act]")]
      .filter((i) => i.value.trim() !== "");
    const biz = [...el.querySelectorAll("[data-fresh-biz]")]
      .filter((i) => i.value.trim() !== "");
    if (!acts.length && !biz.length) return;
    fs.disabled = true;
    for (const i of acts) {
      const v = parseNum(i.value);
      const id = i.dataset.freshId;
      if (i.dataset.freshAct === "wealth_value") {
        await api.post(`/api/wealth/items/${id}/values`, { value: v });
      } else if (i.dataset.freshAct === "goal_amount") {
        await api.put(`/api/goals/${id}`, { current_amount: v });
      } else if (i.dataset.freshAct === "debt_balance") {
        await api.put(`/api/debts/${id}`, { balance: v });
      } else if (i.dataset.freshAct === "rsu_shares") {
        await api.put("/api/rsu", { shares_held: v });
      }
    }
    for (const i of biz) {
      await api.post("/api/business", { kind: i.dataset.freshBiz, amount: parseNum(i.value) });
    }
    await api.post("/api/freshness/derived", {});
    location.reload();
  });
}
