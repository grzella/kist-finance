// Asking the AI, shared by the "Ask AI" dialog (from any view) and the AI improvement tab:
// a stream from /api/llm/ask/stream, then the full result with ratings and a follow-up.

// Views whose computed numbers the server can attach to the question (_ASK_FACTS in app.py).
const ASK_VIEWS = { wealth: "Wealth", expenses: "Fixed Expenses", goals: "Goals", debts: "Loans" };

function askResultHtml(r) {
  const card = (label, res, col) => res ? `<div class="card" style="border-left:3px solid ${col};margin:0">
    <div style="font-weight:600;font-size:.85em">${esc(label)}</div>
    <div style="white-space:pre-wrap;font-size:.9em">${res.ok ? esc(res.text) : `<span class="neg">no answer${res.error ? ": " + esc(res.error) : ""}</span>`}</div></div>` : "";
  const syn = r.synthesis && r.synthesis.ok ? `<div class="card" style="border-left:4px solid var(--accent);margin:0 0 10px">
    <div style="font-weight:600;font-size:.85em">🧭 Verdict — synthesis of both models <span class="muted">(${r.synthesis.by === "cloud" ? "Claude" : "local"})</span></div>
    <div style="white-space:pre-wrap;font-size:.9em">${esc(r.synthesis.text)}</div></div>` : "";
  return syn + `<div class="grid ${r.cloud ? "cols-2" : ""}">
    ${card("🔒 " + (r.local.label || "local"), r.local, TOKENS.pos)}
    ${r.cloud ? card("☁️ " + (r.cloud.label || "Claude"), r.cloud, "#b78cff") : ""}</div>
    ${unsourcedCard(r.unsourced_numbers)}${sourcesCard(r.sources)}
    ${r.log_id && r.best ? `<div class="mt" style="font-size:.85em">Was this answer good? ${rateBtns(r.log_id, null)}
      <button class="askMore" style="font-size:.78em;margin-top:4px">↩ Follow up</button></div>` : ""}`;
}

// Ask the question in `input` and show the answer in `out`. `view` is a key of ASK_VIEWS or nothing.
// Follow-up: the button under an answer parks it on the field; the next question takes it as the
// previous turn and clears it, so an unrelated question never gets stale context.
async function askAi(input, out, view) {
  const prompt = input.value.trim();
  if (!prompt) return;
  const body = { prompt };
  if (view) body.view = view;
  if (input._prev) { body.prev = input._prev; input._prev = null; input.placeholder = input.dataset.ph || ""; }
  out.innerHTML = '<div class="muted askStatus">Asking…</div><div class="askLive" style="white-space:pre-wrap;font-size:.9em"></div>';
  const status = out.querySelector(".askStatus"), live = out.querySelector(".askLive");
  _busy(1);
  try {
    const resp = await fetch("/api/llm/ask/stream", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    if (!resp.ok) throw new Error(`${resp.status} ${await resp.text()}`);
    const reader = resp.body.getReader(), dec = new TextDecoder();
    let buf = "", done = null;
    for (;;) {
      const chunk = await reader.read();
      if (chunk.done) break;
      buf += dec.decode(chunk.value, { stream: true });
      let nl;
      while ((nl = buf.indexOf("\n")) >= 0) {
        const ev = JSON.parse(buf.slice(0, nl));
        buf = buf.slice(nl + 1);
        if (ev.delta) { status.textContent = ""; live.textContent += ev.delta; }
        // a status starts a new stage: the model's sentence before a database call is not the answer
        else if (ev.status) { status.textContent = ev.status + "…"; live.textContent = ""; }
        else if (ev.error) throw new Error(ev.error);
        else if (ev.done) done = ev.done;
      }
    }
    if (!done) throw new Error("connection dropped before the answer finished");
    out.innerHTML = askResultHtml(done);
    bindRate(out);
    const more = out.querySelector(".askMore");
    if (more) more.addEventListener("click", () => {
      input._prev = { q: prompt, a: done.best };
      input.dataset.ph = input.dataset.ph || input.placeholder;
      input.placeholder = "follow up on this answer…";
      input.value = ""; input.focus();
    });
  } catch (e) {
    out.innerHTML = `<div class="neg">Error: ${esc(e.message)}</div>`;
  } finally { _busy(-1); }
}

function bindAsk(input, button, out, viewOf) {
  const go = async () => {
    button.disabled = true;
    try { await askAi(input, out, viewOf ? viewOf() : null); } finally { button.disabled = false; }
  };
  button.addEventListener("click", go);
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !button.disabled) go(); });
}

// The nav dialog: a question gets asked where it comes up, not in Control.
(() => {
  const dlg = document.getElementById("askDlg");
  if (!dlg) return;
  const facts = document.getElementById("askFacts"), row = document.getElementById("askFactsRow");
  const view = () => location.hash.slice(1).split(/[/?]/)[0];
  document.getElementById("askOpen").addEventListener("click", () => {
    const name = ASK_VIEWS[view()];
    row.hidden = !name;
    document.getElementById("askFactsName").textContent = name || "";
    dlg.showModal();
    document.getElementById("askPrompt").focus();
  });
  document.getElementById("askClose").addEventListener("click", () => dlg.close());
  bindAsk(document.getElementById("askPrompt"), document.getElementById("askGo"), document.getElementById("askOut"),
          () => (ASK_VIEWS[view()] && facts.checked ? view() : null));
})();
