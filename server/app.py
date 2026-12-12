"""Kist — local Flask app. Personal data never leaves this machine."""
import json
import queue
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config

CFG = config.setup()  # must run before engine imports (FINANCE_PROJECT_DIR)

from flask import Flask, Response, jsonify, request, send_from_directory  # noqa: E402
from werkzeug.serving import WSGIRequestHandler  # noqa: E402

# ASVS V14.3.3 / CWE-200: the Werkzeug dev server appends
# `Server: Werkzeug/x.y.z Python/x.y.z` to EVERY response, including the 403 from
# `_guard_local_only` — a DNS-rebind / cross-origin page learns exact versions for
# targeted CVEs despite the block. The header is built in the handler layer
# (BaseHTTPRequestHandler.send_response -> version_string()) BEFORE after_request, so
# setting resp.headers["Server"] only appends a second value. Silence it at the source.
WSGIRequestHandler.version_string = lambda self: "kist"  # noqa: E731

import db  # noqa: E402
import engine_bridge as eb  # noqa: E402
import market  # noqa: E402
import forecasts as fc  # noqa: E402
import planner  # noqa: E402

db.init_db()          # base tables (self-contained; replaces external skill)
planner.ensure_tables()
try:
    import metrics as _metrics_mod, em as _em_mod
    _metrics_mod.ensure_tables()
    _em_mod.ensure_tables()
except Exception:
    pass

STATIC = Path(__file__).resolve().parent.parent / "static"
app = Flask(__name__, static_folder=str(STATIC), static_url_path="/static")

# A04 Insecure Design / CWE-770: without a cap `get_json(force=True)` (~40 endpoints) buffers an
# arbitrarily large body into the single Flask worker's memory (memory DoS: a local process or a
# same-origin script passes the guard without an Origin). 256 KiB leaves headroom for the largest
# legitimate body (settings blob, a long AI question); CSV/MT940/OFX import is a CLI path.
MAX_REQUEST_BYTES = 256 * 1024
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES

# Semantic cap on fields that reach the EXPENSIVE LLM sinks (local model / paid cloud in 'both'
# mode). A 200 KiB prompt fits under the body cap but would burn cloud budget or freeze the local
# model. A real finance question is far below 16 KiB.
MAX_PROMPT_CHARS = 16_000


def _cap_prompt_fields(*fields):
    """Return (json, 413) when a text field exceeds MAX_PROMPT_CHARS, else None.
    Fail-closed before the LLM/RAG sink (embedding is expensive too)."""
    for name, val in fields:
        if isinstance(val, str) and len(val) > MAX_PROMPT_CHARS:
            return jsonify({"error": f"{name} too large",
                            "max_chars": MAX_PROMPT_CHARS,
                            "got_chars": len(val)}), 413
    return None


@app.errorhandler(413)
def _too_large(e):
    # JSON instead of Werkzeug's default HTML, consistent with the rest of /api
    return jsonify({"error": "request too large",
                    "max_bytes": MAX_REQUEST_BYTES}), 413


@app.get("/")
def index():
    return send_from_directory(str(STATIC), "index.html")


# /api/experience: a lesson preview saves nothing, and saving or deleting a lesson marks the memory
# itself (experience._mark_stale), so the hook only added a needless reindex after every preview
_RAG_SKIP = ("/api/llm", "/api/rag", "/api/security-review", "/api/health",
             "/api/schedules", "/api/backup", "/api/market/refresh", "/api/experience")


@app.after_request
def _rag_dirty_hook(resp):
    # data changed → mark the AI memory stale; it reindexes itself before the
    # next answer (no more manual "Refresh memory" after adding data)
    try:
        if (request.method in ("POST", "PUT", "DELETE", "PATCH")
                and request.path.startswith("/api/")
                and not request.path.startswith(_RAG_SKIP)
                and resp.status_code < 400):
            planner.set_settings({"rag_dirty": "1"})
    except Exception:
        pass
    return resp


@app.after_request
def _no_cache(resp):
    # local single-user app in active development — always serve fresh JS/CSS/HTML
    p = request.path
    if p == "/" or p.endswith((".js", ".css", ".html")):
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    # cheap hardening for every response: no framing (clickjacking), no MIME
    # sniffing, and don't leak the loopback URL as a referrer to any external link
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    # Content-Security-Policy: all scripts are external files under /static (no
    # inline <script>, no on* handlers), so 'self' is enough — this NEUTRALIZES
    # any injected <script>/onerror even if some field slipped through unescaped
    # (defense in depth for stored data, incl. market text synced from Supabase).
    # 'unsafe-inline' is scoped to styles only (the UI uses inline style="").
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'")
    return resp


def _loopback_hosts():
    """Host/authority values that count as 'this machine'. The app only ever
    binds 127.0.0.1, so a request whose Host is anything else is either a
    DNS-rebinding attack or a misconfiguration."""
    port = str(CFG.get("port", ""))
    hosts = {"127.0.0.1", "localhost", "[::1]", "::1"}
    return hosts | {f"{h}:{port}" for h in hosts}


@app.before_request
def _guard_local_only():
    """No auth by design (localhost, single user) — so we defend the two ways a
    browser could reach this server on the user's behalf without their consent:

    1. DNS rebinding: the attacker's page resolves its own hostname to 127.0.0.1
       and talks to us — but the Host header is then the attacker's domain, not
       loopback. Reject any non-loopback Host.
    2. CSRF: a cross-site POST/PUT/DELETE carries an Origin (or Referer) that
       isn't ours. Reject state-changing API calls whose Origin isn't loopback.
       Same-origin fetches from our own page send Origin=http://127.0.0.1:PORT;
       trusted local tooling (curl, the test client) sends no Origin and passes.
    """
    allowed = _loopback_hosts()
    host = (request.host or "").lower()
    if host and host not in allowed:
        return jsonify({"error": "forbidden host — this app is loopback-only"}), 403
    # Fetch-metadata CSRF defense: the browser stamps Sec-Fetch-Site on every
    # request (including <img>/<form>, which carry NO Origin), and JS cannot forge
    # it. Reject any cross-site hit to /api — this closes side-effecting GETs
    # (e.g. /api/health -> run_due, /api/git?fetch) that the
    # Origin check below misses (mutating methods only, and no Origin on <img>).
    # Local tooling (curl, n8n, the test client) sends no Sec-Fetch-Site and passes.
    # "same-site" is not enough: every other port on localhost is the same site.
    if request.path.startswith("/api/"):
        sfs = request.headers.get("Sec-Fetch-Site")
        if sfs and sfs not in ("same-origin", "none"):
            return jsonify({"error": "cross-site request blocked"}), 403
    if request.method in ("POST", "PUT", "DELETE", "PATCH") and request.path.startswith("/api/"):
        origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
        if origin:
            from urllib.parse import urlparse
            # Bind to our exact host:port. "Origin: null" (sandboxed iframe, no-referrer
            # form) parses to an empty netloc and must not pass as "no Origin".
            port = str(CFG.get("port", ""))
            exact = {f"{h}:{port}" for h in ("127.0.0.1", "localhost", "[::1]")}
            if urlparse(origin).netloc.lower() not in exact:
                return jsonify({"error": "cross-origin request blocked"}), 403
    return None


# ---------- dashboard ----------

@app.get("/api/dashboard/summary")
def dashboard_summary():
    data = eb.dashboard_summary()
    # planned figures: income items from wealth + fixed costs from settings
    w = planner.wealth_summary()
    # net worth from wealth items (source of truth), not the skill's empty
    # accounts/holdings tables
    t = w["totals"]
    assets = w["total"] - t.get("income", 0)
    data["cash_total"] = round(t.get("cushion", 0) + t.get("savings", 0), 2)
    data["investments_total"] = round(t.get("investment", 0), 2)
    data["debt_total"] = w["debt_total"]
    data["loans_total"] = w.get("loans_total", w["debt_total"])
    data["tax_reserve"] = w.get("tax_reserve", 0)
    data["tax_reserve_note"] = w.get("tax_reserve_note")
    data["net_worth"] = round(assets - w["debt_total"], 2)
    data["planned_income"] = round(w["totals"].get("income", 0), 2)
    exp = planner.expense_summary()
    if exp.get("items"):
        # Fixed Expenses tab (new module) — totals always match the items,
        # nothing to keep in sync by hand
        data["planned_costs"] = exp["total_mine"] or None
        data["planned_essential"] = exp["essential_mine"] or None
        mine = sorted((i for i in exp["items"]
                      if i.get("payer") == "me" and i.get("latest_amount")),
                      key=lambda i: -i["latest_amount"])
        top = mine[:8]
        rest = sum(i["latest_amount"] for i in mine[8:])
        data["planned_categories"] = (
            [{"category": i["name"], "total": i["latest_amount"]} for i in top]
            + ([{"category": "other", "total": round(rest, 2)}] if rest else []))
    else:
        # fallback: legacy fixed_costs blob, until the new list has items
        fc = planner.get_json_setting("fixed_costs")
        if fc is not None:
            data["planned_costs"] = fc.get("total_mine")
            data["planned_essential"] = fc.get("essential_mine")
            items = fc.get("items", [])
            mine = sorted((i for i in items if i.get("payer") == "me"),
                          key=lambda i: -i["monthly"])
            top = mine[:8]
            rest = sum(i["monthly"] for i in mine[8:])
            data["planned_categories"] = (
                [{"category": i["name"], "total": i["monthly"]} for i in top]
                + ([{"category": "other", "total": round(rest, 2)}] if rest else []))
    if data.get("planned_costs") and data["planned_income"]:
        data["planned_surplus"] = round(data["planned_income"] - data["planned_costs"], 2)
    planner.ensure_monthly_snapshot()
    return jsonify(data)


@app.get("/api/dashboard/net-worth-history")
def net_worth_history():
    return jsonify(eb.net_worth_history())


# ---------- market / watchlist ----------

@app.get("/api/watchlist")
def watchlist():
    return jsonify({"tickers": market.get_watchlist(), "last_sync": market.last_sync()})


@app.post("/api/watchlist/<ticker>")
def watchlist_add(ticker):
    return jsonify(market.add_ticker(ticker, request.args.get("notes", "")))


@app.delete("/api/watchlist/<ticker>")
def watchlist_remove(ticker):
    return jsonify(market.remove_ticker(ticker))


@app.get("/api/market/prices/<ticker>")
def market_prices(ticker):
    return jsonify(market.prices(ticker, int(request.args.get("days", 365))))


@app.post("/api/market/deepen/<ticker>")
def market_deepen(ticker):
    """Backfill a ticker's full history from Yahoo (keyless) so its chart and
    indicators have depth — for symbols the nightly sync doesn't cover."""
    rng = (request.get_json(silent=True) or {}).get("range", "1y")
    return jsonify({"stored": market.fetch_yahoo_history(ticker, rng)})


@app.get("/api/market/analytics/<ticker>")
def market_analytics(ticker):
    return jsonify(market.analytics(ticker))


@app.post("/api/market/refresh")
def market_refresh():
    out = market.refresh_cache()
    try:  # self-learning: after fresh data, score and record forecasts
        out["forecast_cycle"] = market.record_and_score_forecasts()
    except Exception as e:
        out["forecast_cycle"] = {"error": str(e)[:80]}
    try:  # advance the risk-radar history chart: record today's reading (idempotent per day)
        import risk_radar
        out["radar_snapshot"] = risk_radar.snapshot()
    except Exception as e:
        out["radar_snapshot"] = {"error": str(e)[:80]}
    return jsonify(out)


@app.get("/api/forecast/bands/<path:ticker>")
def forecast_bands(ticker):
    return jsonify(market.ticker_bands(ticker))


@app.get("/api/forecast/selfscore")
def forecast_selfscore():
    return jsonify(market.forecast_selfscore())


@app.get("/api/forecast/calibration")
def forecast_calibration():
    return jsonify(market.forecast_calibration())


@app.post("/api/forecast/cycle")
def forecast_cycle():
    return jsonify(market.record_and_score_forecasts())


@app.get("/api/market/brief")
def market_brief_get():
    return jsonify(market.get_briefs())


@app.post("/api/market/brief/refresh")
def market_brief_refresh():
    """Regenerate a brief now (daily view's "fetch latest" button): pull fresh
    quotes first, then have the local model rewrite the brief from them."""
    kind = (request.get_json(force=True) or {}).get("kind", "daily")
    try:
        market.refresh_cache()
    except Exception:
        pass
    return jsonify(market.generate_brief(kind))


@app.get("/api/fx-analysis")
def fx_analysis():
    return jsonify(market.fx_analysis())


@app.get("/api/risk-radar")
def risk_radar_get():
    import risk_radar
    return jsonify(risk_radar.full())


@app.post("/api/risk-radar/snapshot")
def risk_radar_snap():
    import risk_radar
    return jsonify({"ok": risk_radar.snapshot()})


@app.put("/api/market/target/<ticker>")
def market_target(ticker):
    body = request.get_json(force=True)
    return jsonify(market.set_target(ticker, body["target"]))


# ---------- forecasts ----------





@app.post("/api/forecast/mortgage")
def forecast_mortgage():
    return jsonify(fc.mortgage_overpayment(request.get_json(force=True)))


# ---------- wealth ----------

@app.get("/api/wealth/summary")
def wealth_summary():
    return jsonify(planner.wealth_summary())


@app.get("/api/wealth/overview")
def wealth_overview():
    return jsonify(planner.wealth_overview())


@app.post("/api/wealth/items")
def wealth_item_add():
    return jsonify({"id": planner.add_wealth_item(request.get_json(force=True))}), 201


@app.put("/api/wealth/items/<item_id>")
def wealth_item_update(item_id):
    planner.update_wealth_item(item_id, request.get_json(force=True))
    return jsonify({"ok": True})


@app.delete("/api/wealth/items/<item_id>")
def wealth_item_delete(item_id):
    planner.delete_wealth_item(item_id)
    return jsonify({"ok": True})


@app.post("/api/wealth/items/<item_id>/values")
def wealth_value_add(item_id):
    planner.add_wealth_value(item_id, request.get_json(force=True))
    return jsonify({"ok": True}), 201


@app.get("/api/wealth/items/<item_id>/history")
def wealth_history(item_id):
    return jsonify(planner.wealth_item_history(item_id))


# ---------- fixed expenses ----------

@app.get("/api/expenses/summary")
def expenses_summary():
    return jsonify(planner.expense_summary())


@app.post("/api/expenses/items")
def expenses_item_add():
    return jsonify({"id": planner.add_expense_item(request.get_json(force=True))}), 201


@app.put("/api/expenses/items/<item_id>")
def expenses_item_update(item_id):
    planner.update_expense_item(item_id, request.get_json(force=True))
    return jsonify({"ok": True})


@app.delete("/api/expenses/items/<item_id>")
def expenses_item_delete(item_id):
    planner.delete_expense_item(item_id)
    return jsonify({"ok": True})


@app.post("/api/expenses/items/<item_id>/values")
def expenses_value_set(item_id):
    from datetime import date as _date
    body = request.get_json(force=True)
    planner.set_expense_value(item_id, body.get("month") or _date.today().strftime("%Y-%m"),
                              body["amount"])
    return jsonify({"ok": True}), 201


@app.get("/api/expenses/items/<item_id>/history")
def expenses_item_history(item_id):
    return jsonify(planner.expense_item_history(item_id))


# ---------- goals ----------

@app.get("/api/goals")
def goals_list():
    return jsonify(planner.list_goals())


@app.post("/api/goals")
def goals_add():
    return jsonify({"id": planner.add_goal(request.get_json(force=True))}), 201


@app.put("/api/goals/<goal_id>")
def goals_update(goal_id):
    planner.update_goal(goal_id, request.get_json(force=True))
    return jsonify({"ok": True})


@app.delete("/api/goals/<goal_id>")
def goals_delete(goal_id):
    planner.delete_goal(goal_id)
    return jsonify({"ok": True})


# ---------- job offers ----------

@app.get("/api/offers")
def offers_list():
    return jsonify(planner.list_offers())


@app.post("/api/offers")
def offers_add():
    return jsonify({"id": planner.add_offer(request.get_json(force=True))}), 201


@app.put("/api/offers/<offer_id>")
def offers_update(offer_id):
    n = planner.update_offer(offer_id, request.get_json(force=True))
    if n is None:
        return jsonify({"error": "offer not found"}), 404
    if not n:  # a typo in a field name (e.g. note_append) must not pass as a save
        return jsonify({"error": "no known fields"}), 400
    return jsonify({"ok": True})


@app.delete("/api/offers/<offer_id>")
def offers_delete(offer_id):
    planner.delete_offer(offer_id)
    return jsonify({"ok": True})


# ---------- debts ----------

@app.get("/api/debts")
def debts_list():
    return jsonify(planner.list_debts())


@app.post("/api/debts")
def debts_add():
    return jsonify({"id": planner.add_debt(request.get_json(force=True))}), 201


@app.put("/api/debts/<debt_id>")
def debts_update(debt_id):
    planner.update_debt(debt_id, request.get_json(force=True))
    return jsonify({"ok": True})


@app.post("/api/debts/<debt_id>/overpay")
def debts_overpay(debt_id):
    planner.overpay_debt(debt_id, request.get_json(force=True))
    return jsonify({"ok": True})


@app.delete("/api/debts/<debt_id>")
def debts_delete(debt_id):
    planner.delete_debt(debt_id)
    return jsonify({"ok": True})


# ---------- recommendation ----------

@app.get("/api/cashflow")
def cashflow():
    return jsonify(planner.cashflow(int(request.args.get("months", 15))))


@app.get("/api/stress-test")
def stress_test():
    """Deterministic fire drill: equity −25%, rates +2pp, income stops —
    plus a Guyton-Klinger withdrawal policy with guardrails."""
    import stress
    return jsonify(stress.run())


@app.get("/api/fire-projection")
def fire_projection():
    return jsonify(planner.fire_projection())


@app.get("/api/invest-plan")
def invest_plan():
    return jsonify(planner.invest_plan())


@app.get("/api/github-activity")
def github_activity():
    return jsonify(planner.github_activity(int(request.args.get("days", 90))))


@app.get("/api/taxes")
def taxes():
    return jsonify(planner.tax_summary())


@app.get("/api/allocation")
def allocation():
    return jsonify(planner.allocation())


def _code_mtime():
    """Newest modification time of the server code (server/*.py)."""
    try:
        return max(f.stat().st_mtime for f in Path(__file__).resolve().parent.glob("*.py"))
    except Exception:
        return 0


_CODE_MTIME_AT_START = _code_mtime()


@app.get("/api/health")
def health():
    try:  # scheduled tasks piggyback on health: run at first app-open past due, in the background
        import schedules
        schedules.run_due_async()
    except Exception:
        pass
    out = planner.health()
    # Scheduled tasks whose last attempt failed — explicit, as warn.
    try:
        import schedules
        for f in schedules.failed_tasks():
            out["tasks"].append({"name": f"Schedule: {f['label']}", "freq": "per schedule",
                                 "last": f["at"], "status": "warn",
                                 "detail": f"last attempt FAILED — {f['error']}"})
    except Exception:
        pass
    # The server runs older code than what is on disk (git pull / edit without a
    # restart): the browser gets the new JS, the backend the old API — "nothing works".
    out["code_stale"] = _code_mtime() > _CODE_MTIME_AT_START + 1
    out["restart_cmd"] = f"cd {Path(__file__).resolve().parent.parent} && ./run.sh"
    if out["code_stale"]:
        out["tasks"].append({"name": "App server", "freq": "—", "last": "—", "status": "warn",
                             "detail": "server/ code changed after start — restart the app (./run.sh)"})
    ts = out["tasks"]
    out["summary"] = {"ok": sum(1 for t in ts if t["status"] == "ok"),
                      "warn": sum(1 for t in ts if t["status"] == "warn"),
                      "error": sum(1 for t in ts if t["status"] == "error"), "total": len(ts)}
    return jsonify(out)


@app.get("/api/schedules")
def schedules_get():
    import schedules
    return jsonify(schedules.get_schedules())


@app.post("/api/schedules/<task_id>")
def schedules_set(task_id):
    import schedules
    return jsonify(schedules.set_schedule(task_id, request.get_json(force=True)))


@app.get("/api/data-inventory")
def data_inventory():
    return jsonify(planner.data_inventory())


@app.get("/api/git")
def git_status():
    return jsonify(planner.git_status(do_fetch=request.args.get("fetch", "1") != "0"))


@app.get("/api/app-config")
def app_config_get():
    cfg = planner.get_app_config()
    rows = eb._rows("select count(*) c from wealth_items")
    cfg["has_data"] = bool(rows and rows[0]["c"] > 0)
    return jsonify(cfg)


@app.post("/api/app-config")
def app_config_save():
    return jsonify(planner.save_app_config(request.get_json(force=True)))


@app.post("/api/data/wipe")
def data_wipe():
    """Fresh start: delete the local database (incl. settings) and re-init —
    the wizard runs again. Requires an explicit confirm flag."""
    if not request.get_json(force=True).get("confirm"):
        return jsonify({"ok": False, "error": "confirm required"}), 400
    import os as _os
    import db as _db
    root = _db.get_finance_dir()
    for f in ("finance.db", "finance.db-wal", "finance.db-shm"):
        try:
            _os.remove(str(root / f))
        except FileNotFoundError:
            pass
    _db.init_db()
    planner.ensure_tables()
    return jsonify({"ok": True})


@app.post("/api/sample-data")
def sample_data():
    """Load the demo persona into a fresh DB (wizard 'just show me around')."""
    import subprocess
    import sys as _sys
    seed = Path(__file__).resolve().parent.parent / "seed.py"
    r = subprocess.run([_sys.executable, str(seed)], capture_output=True, text=True, timeout=60)
    ok = r.returncode == 0
    return jsonify({"ok": ok, "output": (r.stdout + r.stderr)[-400:]}), (200 if ok else 500)


@app.get("/api/llm/status")
def llm_status():
    import llm_local
    return jsonify(llm_local.status())


@app.post("/api/llm/chat")
def llm_chat():
    import llm_local
    b = request.get_json(force=True)
    prompt, system = b.get("prompt", ""), b.get("system")
    too_big = _cap_prompt_fields(("prompt", prompt), ("system", system))
    if too_big:
        return too_big
    out = llm_local.chat(prompt, system=system)
    return jsonify({"ok": out is not None, "text": out})


@app.get("/api/llm/config")
def llm_config():
    import llm_local, llm_cloud
    mode = planner.get_setting("ai_mode") or "local"
    return jsonify({"ai_mode": mode, "local": llm_local.status(), "cloud": llm_cloud.status()})


@app.post("/api/llm/config")
def llm_config_save():
    mode = request.get_json(force=True).get("ai_mode", "local")
    if mode not in ("local", "both"):
        mode = "local"
    planner.set_settings({"ai_mode": mode})
    return jsonify({"ai_mode": mode})


@app.post("/api/llm/ask")
def llm_ask():
    """Ask a question per the AI mode: 'local' = local model only;
    'both' = local AND Claude (for comparison — best result from the pair)."""
    args, err = _ask_args(request.get_json(force=True))
    return err or jsonify(_ai_answer(**args))


# Views whose computed numbers the ask dialog can attach (the same pattern as the second
# opinion on recommendations: the code computes, the model comments).
_ASK_FACTS = {"wealth": ("Wealth", planner.wealth_summary),
              "expenses": ("Fixed Expenses", planner.expense_summary),
              "goals": ("Goals", planner.list_goals),
              "debts": ("Loans", planner.list_debts)}
_FACTS_CHARS = 4000   # numbers cost about a token per digit, so this is up to ~3k of a 16k context
_PREV_CHARS = 2000    # the previous answer in a follow-up: as much as the prompt log keeps


def _ask_args(b):
    """_ai_answer arguments from the request body, shared by /api/llm/ask and the stream:
    (kwargs, None) or (None, error response)."""
    prompt, system, prev = b.get("prompt", ""), b.get("system"), b.get("prev") or {}
    too_big = _cap_prompt_fields(("prompt", prompt), ("system", system),
                                 ("prev.q", prev.get("q")), ("prev.a", prev.get("a")))
    if too_big:
        return None, too_big
    args = {"prompt": prompt, "system": system, "use_rag": b.get("rag", True), "caller": "llm_ask"}
    if isinstance(prev.get("q"), str) and isinstance(prev.get("a"), str):
        args["history"] = [{"role": "user", "content": prev["q"]},
                           {"role": "assistant", "content": prev["a"][:_PREV_CHARS]}]
    view = _ASK_FACTS.get(b.get("view"))
    if view:
        try:
            args["facts"] = (f"FACTS FROM THE {view[0].upper()} VIEW (computed by the app):\n"
                             + json.dumps(view[1](), ensure_ascii=False, default=str)[:_FACTS_CHARS])
            args["caller"] = "llm_ask:" + b["view"]
        except Exception:
            pass  # the question goes without view facts, like one from the plain field
    return args, None


@app.post("/api/llm/ask/stream")
def llm_ask_stream():
    """Same as /api/llm/ask, but as JSON lines while it works: {"delta"} with a piece of the
    local answer, {"status"} between stages (the UI then clears the shown text), finally
    {"done": full result}. Without the stream the screen stayed blank for the whole generation."""
    args, err = _ask_args(request.get_json(force=True))
    if err:
        return err
    events = queue.Queue()

    def work():
        # a separate thread: the pipeline pushes events through callbacks, Flask pulls a generator
        try:
            out = _ai_answer(on_delta=lambda text: events.put({"delta": text}),
                             on_status=lambda text: events.put({"status": text}), **args)
            events.put({"done": out})
        except Exception as e:
            events.put({"error": f"{type(e).__name__}: {str(e)[:200]}"})
        events.put(None)

    threading.Thread(target=work, daemon=True).start()
    return Response((json.dumps(ev, ensure_ascii=False) + "\n" for ev in iter(events.get, None)),
                    mimetype="application/x-ndjson")


def _ai_answer(prompt, system=None, use_rag=True, caller="_ai_answer", history=None, facts="",
               on_delta=None, on_status=None):
    """The app's shared AI pipeline: RAG grounding → local model → (both mode:
    cloud + verdict synthesis) → prompt log. Used by /api/llm/ask AND internal
    analyses (e.g. the AI second opinion on recommendations) — the Control
    Center mode governs all of it. history (follow-up) and facts (view numbers)
    add context; on_delta and on_status stream the local answer for /api/llm/ask/stream."""
    import llm_local, llm_cloud, finance_prompt, rag, llm_log
    system = system or finance_prompt.SYSTEM
    started = time.monotonic()
    llm_local.trace_start()
    mode = planner.get_setting("ai_mode") or "local"
    if use_rag and planner.get_setting("rag_dirty") == "1":
        if on_status:
            on_status("refreshing memory after a data change")
        try:
            rag.reindex()
        except Exception:
            pass
    # a follow-up ("and a year ago?") carries no topic of its own, so the search also gets the previous question
    query = (history[0]["content"] + " " + prompt) if history else prompt
    ctx, sources = rag.context_with_sources(query) if use_rag else ("", [])
    ask = "\n\n".join(filter(None, [ctx, facts])) + "\n\nQuestion: " + prompt if ctx or facts else prompt
    out = {"mode": mode, "rag_used": bool(ctx), "sources": sources}
    # Local model gets a read-only SQL tool: it can CHECK real numbers in the
    # database instead of guessing from RAG excerpts. Falls back to plain chat
    # when the server has no tool support (or the tool run yields nothing).
    import ai_answer
    lt, via_tools, sql_out = ai_answer.ask_local(ask, system, history=history,
                                                 on_delta=on_delta, on_status=on_status)
    out["local"] = {"ok": lt is not None, "text": lt, "tools": via_tools,
                    "label": llm_local.status().get("model", "local")}
    if lt is None:
        out["local"]["error"] = llm_local.error_hint()
    if mode == "both":
        if on_status:
            on_status("asking Claude")
        # the cloud client takes one text, so the previous turn goes inside it
        prev = "".join(f"[{m['role']}]: {m['content']}\n\n" for m in history or [])
        ct = llm_cloud.chat(prev + ask, system=system)
        out["cloud"] = {"ok": ct is not None, "text": ct, "label": llm_cloud.status().get("model", "Claude")}
        # Synthesis: reconcile the two answers into ONE verdict (best of both).
        if lt and ct:
            synth = ("Two analysts answered the same personal-finance question. "
                     "Reconcile them into ONE recommendation: where they agree, where "
                     "they differ, then a single bottom-line sentence.\n\n"
                     f"QUESTION:\n{prompt}\n\n[LOCAL]:\n{lt}\n\n[CLAUDE]:\n{ct}")
            sy = llm_cloud.chat(synth, system=system)
            by = "cloud"
            if not sy:
                sy = llm_local.chat(synth, system=system)
                by = "local"
            if sy:
                out["synthesis"] = {"ok": True, "text": sy, "by": by}
    # best single answer (synthesis > cloud > local)
    best = (out.get("synthesis") or {}).get("text") or \
           (out.get("cloud") or {}).get("text") or out["local"]["text"]
    # money answers: numbers the model did not get from the context or SQL go in a separate
    # field (the UI shows them apart), not in the answer text or llm_log
    unsourced = ai_answer.unsourced_numbers(best, ask + "\n" + sql_out) if best else []
    out["unsourced_numbers"] = unsourced
    out["best"] = best
    out["log_id"] = llm_log.record(prompt, out, caller=caller,
                                   duration_ms=round((time.monotonic() - started) * 1000),
                                   calls=llm_local.trace_take())
    return out


@app.get("/api/recommendation/ai")
def recommendation_ai_last():
    return jsonify(planner.get_json_setting("ai_recs_opinion", {}))


@app.post("/api/recommendation/ai")
def recommendation_ai():
    """AI second opinion on the app's recommendations — the rule engine computes
    them, the AI (local / local+Claude per the Control mode) assesses them,
    suggests changes and points out what's missing. Result is stored."""
    import json as _json
    from datetime import datetime
    rec = planner.recommendation()
    items = "\n".join("- " + (r.get("text") or "") for r in (rec.get("items") or [])[:10])
    facts = _json.dumps(rec.get("facts") or {}, ensure_ascii=False)
    prompt = ("My finance app's rule engine produced the recommendations below. "
              "Assess them: which do you agree with and why, what would you change, "
              "and which ONE recommendation is missing. Be concise.\n\n"
              f"RECOMMENDATIONS:\n{items}\n\nFACTS: {facts}")
    out = _ai_answer(prompt, caller="recommendation_ai")
    stored = {"at": datetime.now().isoformat(timespec="minutes"), "mode": out["mode"],
              "rag_used": out["rag_used"], "text": out.get("best"),
              "unsourced_numbers": out.get("unsourced_numbers") or [],
              "sources": out.get("sources") or [],
              "by": "synthesis" if out.get("synthesis") else ("cloud" if (out.get("cloud") or {}).get("ok") else ("local (cloud did not answer)" if out["mode"] == "both" else "local"))}
    if stored["text"]:
        planner.set_settings({"ai_recs_opinion": _json.dumps(stored, ensure_ascii=False)})
    return jsonify(stored if stored["text"] else {"error": "AI offline — start a local model (Control → AI mode)"})


@app.get("/api/llm/log")
def llm_log_view():
    import llm_log
    return jsonify({"stats": llm_log.stats(), "by_caller": llm_log.stats_by_caller(),
                    "recent": llm_log.recent(int(request.args.get("n", 25)))})


@app.get("/api/ai/improve")
def ai_improve_status():
    """The "AI improvement" area in Control: state, what runs by itself, what to do."""
    import ai_improve
    return jsonify(ai_improve.status())


@app.post("/api/restart")
def app_restart():
    """Restart from the "old code" banner: launches run.sh in a new process session (run.sh stops
    the port owner and starts a new instance on the current code) and this instance exits once
    the response is out. Not an in-place execv: Werkzeug makes the listening socket inheritable
    (WERKZEUG_SERVER_FD), so the new image hit "Address already in use". Fixed path."""
    import os
    import subprocess
    import threading
    app_dir = Path(__file__).resolve().parent.parent
    log = open(app_dir / "outputs" / "restart.log", "ab") if (app_dir / "outputs").is_dir() else subprocess.DEVNULL
    subprocess.Popen(["bash", str(app_dir / "run.sh")], cwd=str(app_dir), stdout=log, stderr=subprocess.STDOUT,
                     stdin=subprocess.DEVNULL, start_new_session=True, env=dict(os.environ, KIST_NO_OPEN="1"))
    threading.Timer(1.0, lambda: os._exit(0)).start()
    return jsonify({"ok": True})


@app.post("/api/llm/log/<lid>/rating")
def llm_log_rate(lid):
    """👍/👎 on an answer — the only signal of whether answers (and the lessons that
    shaped them) are actually good."""
    import llm_log
    try:
        llm_log.rate(lid, (request.get_json(silent=True) or {}).get("rating", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "rating must be -1, 0 or 1"}), 400
    return jsonify({"ok": True})


@app.post("/api/experience")
def experience_learn():
    """Distill a good Q+A into a transferable lesson ('learn from this'). The lesson then
    grounds future similar questions, so the UI shows it before saving:
    {"question", "answer", "preview": true} → lesson WITHOUT saving (preview never saves);
    {"question", "lesson", "log_id"} → save the approved, possibly edited lesson after the same
    sanitizing as distillation; exactly the approved text is saved (the server only adds a
    missing final period). When sanitizing would cut it → 409 with the proposal in "lesson",
    nothing saved; empty, too short or NONE → 400.
    Without preview and without lesson: distill and save at once, as before the preview (scripts, tests)."""
    import experience
    b = request.get_json(force=True, silent=True)
    if not isinstance(b, dict):
        return jsonify({"ok": False, "error": "expected a JSON object"}), 400
    question = b.get("question", "")
    if b.get("preview"):
        lesson = experience.distill(question, b.get("answer", ""))
        return jsonify({"ok": True, "preview": True, "lesson": lesson} if lesson else
                       {"ok": False, "error": "no transferable lesson found (or AI offline)"})
    if "lesson" in b:
        lesson, problem = experience.approve(question, b.get("lesson"))
        if problem == "changed":
            return jsonify({"ok": False, "lesson": lesson, "error": "cut to whole sentences the "
                            "lesson looks like the one in the field: check it and save again"}), 409
        if problem:
            why = {"none": "this is a NONE refusal, not a lesson",
                   "trimmed": "too little is left after cutting to whole sentences"}.get(problem, "empty or too short")
            return jsonify({"ok": False, "error": why + ": nothing saved"}), 400
    else:
        lesson = experience.learn(question, b.get("answer", ""))
    if lesson and b.get("log_id"):
        # "learn from this" is a stronger "good answer", so it counts as 👍 too;
        # otherwise the answer stayed in the "unrated" step despite the click
        import llm_log
        llm_log.rate(b["log_id"], 1)
    return jsonify({"ok": True, "lesson": lesson} if lesson else
                   {"ok": False, "error": "no transferable lesson found (or AI offline)"})


@app.get("/api/experiences")
def experiences_list():
    import experience
    return jsonify({"experiences": experience.listing()})


@app.delete("/api/experiences/<eid>")
def experience_delete(eid):
    import experience
    experience.delete(eid)
    return jsonify({"ok": True})


@app.get("/api/rag/status")
def rag_status():
    import rag
    return jsonify(rag.status())


@app.post("/api/rag/reindex")
def rag_reindex():
    import rag
    return jsonify(rag.reindex())


@app.get("/api/backup/status")
def backup_status():
    import data_backup as backup
    return jsonify(backup.status())


@app.post("/api/backup/config")
def backup_config():
    import data_backup as backup
    return jsonify(backup.set_destination(request.get_json(force=True).get("dir", "")))


@app.post("/api/backup/run")
def backup_run():
    import data_backup as backup
    return jsonify(backup.create_backup())


@app.post("/api/backup/restore")
def backup_restore():
    import data_backup as backup
    return jsonify(backup.restore(request.get_json(force=True).get("file", "")))


@app.post("/api/backup/auto")
def backup_auto():
    import data_backup as backup
    return jsonify(backup.set_auto(bool(request.get_json(force=True).get("enabled"))))


@app.get("/api/security-review")
def security_review_last():
    return jsonify(planner.get_json_setting("last_security_review", {}))


@app.post("/api/security-review/run")
def security_review_run():
    import json as _json
    import security_review as _sr
    report = _sr.run(full=True)
    planner.set_settings({"last_security_review": _json.dumps(report, ensure_ascii=False)})
    return jsonify(report)


@app.get("/api/market-barometer")
def barometer_list():
    src = request.args.get("sources")
    return jsonify(planner.list_barometer(src.split(",") if src is not None else None))


@app.post("/api/market-barometer")
def barometer_add():
    return jsonify({"id": planner.add_barometer_point(request.get_json(force=True))}), 201


@app.post("/api/market-barometer/levels")
def barometer_levels_import():
    import barometer_collect
    d = request.get_json(force=True)
    try:
        return jsonify(barometer_collect.import_levels(d.get("text") or "", d.get("label") or "", d.get("role") or None)), 201
    except ValueError:
        # fixed message: CodeQL treats str(e) returned to the client as stack-trace exposure
        ccy = (planner.get_setting("base_currency") or "PLN").upper()
        return jsonify({"ok": False, "error": f"could not parse the levels.fyi text: paste the summary for a location priced in {ccy}, with a median or a levels table"}), 400


@app.delete("/api/market-barometer/<bid>")
def barometer_delete(bid):
    planner.delete_barometer_point(bid)
    return jsonify({"ok": True})


@app.get("/api/freshness")
def freshness_get():
    return jsonify(planner.freshness())


@app.post("/api/freshness/derived")
def freshness_derived():
    return jsonify(planner.refresh_derived())


@app.get("/api/reminders")
def reminders_list():
    return jsonify(planner.list_reminders())


@app.post("/api/reminders")
def reminders_add():
    return jsonify({"id": planner.add_reminder(request.get_json(force=True))}), 201


@app.put("/api/reminders/<rid>")
def reminders_update(rid):
    planner.update_reminder(rid, request.get_json(force=True))
    return jsonify({"ok": True})


@app.delete("/api/reminders/<rid>")
def reminders_delete(rid):
    planner.delete_reminder(rid)
    return jsonify({"ok": True})


@app.put("/api/recommendation/outcome")
def recommendation_outcome():
    b = request.get_json(force=True) or {}
    try:
        return jsonify(planner.set_rec_outcome(b.get("key", ""), b.get("outcome") or "", b.get("note") or ""))
    except KeyError:
        return jsonify({"error": "unknown recommendation"}), 404
    except ValueError:
        return jsonify({"error": "outcome: done / rejected / obsolete"}), 400


@app.get("/api/recommendation/review")
def recommendation_review():
    return jsonify(planner.rec_review())


@app.get("/api/metrics")
def metrics_summary():
    import metrics
    return jsonify(metrics.summary())


@app.post("/api/metrics/snapshot")
def metrics_snapshot():
    import metrics
    return jsonify({"point": metrics.record_point(), "month": metrics.record_month()})


@app.get("/api/trajectory")
def trajectory():
    import metrics
    a = request.args
    def _f(k, d=0.0):
        try:
            return float(a.get(k, d))
        except (TypeError, ValueError):
            return d
    return jsonify(metrics.trajectory(
        months=int(_f("months", 24)), bonus=a.get("bonus", "1") not in ("0", "false"),
        rsu_shock_pct=_f("rsu"), usd_shock_pct=_f("usd"),
        real=a.get("real", "0") in ("1", "true")))


@app.get("/api/em")
def em_summary():
    import em
    return jsonify(em.summary())


@app.post("/api/em/log")
def em_log_add():
    import em
    try:
        return jsonify(em.add_log(request.get_json(force=True) or {})), 201
    except ValueError as e:
        return jsonify({"error": f"missing field: {e}"}), 400


@app.delete("/api/em/log/<eid>")
def em_log_delete(eid):
    import em
    em.delete_log(eid)
    return jsonify({"ok": True})


@app.put("/api/em/week")
def em_week_put():
    import em
    return jsonify(em.put_week(request.get_json(force=True) or {}))


@app.put("/api/em/plan")
def em_plan_put():
    import em
    b = request.get_json(force=True) or {}
    try:
        return jsonify(em.set_plan_state(b.get("idx", 0), b.get("status", "todo"), b.get("note", "")))
    except ValueError:
        return jsonify({"error": "status: todo / doing / done"}), 400


@app.get("/api/recommendation")
def recommendation():
    return jsonify(planner.recommendation())


@app.get("/api/wealth-stage")
def wealth_stage():
    return jsonify(planner.wealth_stage_now())


@app.get("/api/goal-scenarios")
def goal_scenarios():
    return jsonify(planner.goal_scenarios() or {})


@app.get("/api/recommendation/xtb")
def recommendation_xtb():
    return jsonify(planner.xtb_recommendation() or {})


# ---------- actions ----------

@app.get("/api/actions")
def actions_list():
    return jsonify(planner.list_actions())


@app.post("/api/actions")
def actions_add():
    return jsonify({"id": planner.add_action(request.get_json(force=True))}), 201


@app.put("/api/actions/<action_id>")
def actions_update(action_id):
    planner.update_action(action_id, request.get_json(force=True))
    return jsonify({"ok": True})


@app.delete("/api/actions/<action_id>")
def actions_delete(action_id):
    planner.delete_action(action_id)
    return jsonify({"ok": True})


# ---------- side business ----------

@app.get("/api/business")
def biz_summary():
    return jsonify(planner.biz_summary())


@app.get("/api/business/marketing")
def biz_marketing():
    return jsonify(planner.business_marketing())


@app.post("/api/business")
def biz_add():
    return jsonify({"id": planner.add_biz_entry(request.get_json(force=True))}), 201


@app.delete("/api/business/<entry_id>")
def biz_delete(entry_id):
    planner.delete_biz_entry(entry_id)
    return jsonify({"ok": True})


# ---------- audit ----------

@app.get("/api/audit")
def audit():
    return jsonify(planner.audit_log(
        entity=request.args.get("entity"),
        limit=int(request.args.get("limit", 500))))


# ---------- settings ----------

@app.get("/api/settings")
def settings_get():
    return jsonify(planner.settings())


@app.put("/api/settings")
def settings_put():
    # public writer: drops security-sensitive keys (they have dedicated endpoints)
    return jsonify(planner.set_settings_public(request.get_json(force=True)))


# ---------- RSU ----------

@app.get("/api/rsu")
def rsu_get():
    out = market.get_rsu()
    out["shares_history"] = market.rsu_shares_history()
    return jsonify(out)


@app.put("/api/rsu")
def rsu_put():
    return jsonify(market.update_rsu(request.get_json(force=True)))


@app.get("/api/rsu/sales")
def rsu_sales_list():
    return jsonify({"sales": market.rsu_sales(), "tax": market.rsu_tax_summary()})


@app.post("/api/rsu/sales")
def rsu_sales_add():
    body = request.get_json(force=True)
    if not body.get("shares") or not body.get("price_usd"):
        return jsonify({"error": "shares and price_usd are required"}), 400
    return jsonify(market.log_rsu_sale(body)), 201


@app.delete("/api/rsu/sales/<sid>")
def rsu_sales_delete(sid):
    market.delete_rsu_sale(sid)
    return jsonify({"ok": True})


@app.get("/api/rsu/advanced")
def rsu_advanced():
    return jsonify(market.rsu_advanced())


@app.get("/api/rsu/accuracy")
def rsu_accuracy():
    return jsonify(market.rsu_accuracy())


@app.post("/api/rsu/snapshot")
def rsu_snapshot():
    # hittable by a daily automation so predictions accrue without opening the tab
    return jsonify(market.rsu_accuracy())


@app.get("/api/rsu/analysis")
def rsu_analysis():
    return _analysis("rsu_vest_analysis")


SKILL_STATES = ("have", "partial", "missing")
CERT_STATES = ("planned", "in progress", "done")


def _clean_ai_learning_state(body):
    """The browser owns this blob (status dropdowns + a progress log), so only known values
    and bounded strings get stored; it is rendered back into the DOM by ailearn.js."""
    def pick(src, allowed):
        src = src if isinstance(src, dict) else {}
        return {str(k)[:60]: v for k, v in src.items() if v in allowed}
    log = []
    for e in (body.get("log") if isinstance(body.get("log"), list) else [])[-200:]:
        if isinstance(e, dict) and str(e.get("text") or "").strip():
            log.append({"date": str(e.get("date") or "")[:10], "text": str(e["text"]).strip()[:500]})
    return {"skills": pick(body.get("skills"), SKILL_STATES),
            "certs": pick(body.get("certs"), CERT_STATES), "log": log}


@app.get("/api/ai-learning")
def ai_learning_get():
    """AI learning tab: the assessment (authored by you or any AI assistant, `analysis_ai_learning`)
    plus your own progress (`ai_learning_state`), kept apart so a refreshed assessment never
    overwrites what you ticked off."""
    import ai_learning
    return jsonify({"content": planner.get_json_setting("analysis_ai_learning", {}),
                    "state": planner.get_json_setting("ai_learning_state", {}),
                    "history": ai_learning.history()})


@app.put("/api/ai-learning/state")
def ai_learning_state_put():
    import json as _json
    body = request.get_json(force=True)
    state = _clean_ai_learning_state(body if isinstance(body, dict) else {})
    planner.set_settings({"ai_learning_state": _json.dumps(state, ensure_ascii=False)})
    return jsonify({"ok": True})


@app.get("/api/ai-learning/repos")
def ai_learning_repos_get():
    import ai_learning
    return jsonify(ai_learning.repos_config())


@app.put("/api/ai-learning/repos")
def ai_learning_repos_put():
    """The one browser-facing writer for `commit_repos` / `commit_author` (the generic settings
    writer blocks them): only existing git working copies are stored, at most 20."""
    import ai_learning
    result, err = ai_learning.set_repos(request.get_json(force=True, silent=True))
    return (jsonify({"error": err}), 400) if err else jsonify(result)


@app.post("/api/ai-learning/score")
def ai_learning_score():
    """Score from your repositories: evidence, statuses and the 0-5 level are computed in code,
    the local model only writes the narration. Appends one point to the history."""
    import ai_learning
    result, status = ai_learning.run_score()
    return jsonify(result), status


@app.get("/api/analysis/<name>")
def analysis(name):
    resp = _analysis("analysis_" + name)
    data = resp.get_json()
    if name == "property" and isinstance(data, dict):
        # One rate source (base_currency) instead of a second request and a constant in the view.
        try:
            data["eur_to_base"] = market.fx_to_base("EUR")
        except Exception:
            data["eur_to_base"] = None
        return jsonify(data)
    return resp


def _data_changed_at():
    """Last change of the source data (rsu.json, loans, wealth, expenses) — to judge whether an
    analysis snapshot (as_of) is still current."""
    stamps = []
    try:
        from datetime import datetime as _dt
        p = market._rsu_path()
        if p.exists():
            stamps.append(_dt.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d"))
    except Exception:
        pass
    for q in ("select max(updated_at) m from debts", "select max(created_at) m from wealth_values",
              "select max(created_at) m from expense_values", "select max(created_at) m from debt_values"):
        try:
            v = eb._rows(q)[0]["m"]
            if v:
                stamps.append(str(v)[:10])
        except Exception:
            pass
    return max(stamps) if stamps else None


def _analysis(key):
    data = planner.get_json_setting(key, {})
    if isinstance(data, dict) and data.get("as_of"):
        changed = _data_changed_at()
        as_of = str(data["as_of"])[:10]
        if changed and changed > as_of:
            data["stale"] = {"as_of": as_of, "data_changed_at": changed}
            data["key"] = key
    return jsonify(data)


def main():
    print(f"[budget-app] data dir: {CFG['finance_dir']}")
    print(f"[budget-app] http://127.0.0.1:{CFG['port']}")
    app.run(host="127.0.0.1", port=CFG["port"], debug=False)


if __name__ == "__main__":
    main()
