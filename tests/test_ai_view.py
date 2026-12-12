"""The AI views (ai.js, recs.js, the shared question from ask.js) and the sources card from api.js run in Node on
the real code with a fake DOM and fetch (skipped without node). Guards two things from the local LLM audit:
answer sources are visible and escaped (the sources field of /api/llm/ask), and "Learn from this" first shows
a lesson preview and saves only after Save (roadmap R10)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "static" / "js"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="no node")

XSS = "<img src=x onerror=alert(1)>"
XSS_ESC = "&lt;img src=x onerror=alert(1)&gt;"

# Fake DOM: as much as ai.js/recs.js use. An element remembers its listeners, querySelector always
# returns the same element for a selector, insertAdjacentElement records what was inserted after it.
# There are sc.learns "Learn from this" log entries (1 by default); setTimeout fires at once,
# and route() only counts calls, to show whether the view would redraw.
RUNNER = r"""
const fs = require("fs"), vm = require("vm");
const [apiJs, askJs, aiJs, recsJs, scenarioFile] = process.argv.slice(2);
const sc = JSON.parse(fs.readFileSync(scenarioFile, "utf8"));
const calls = [];
const created = [];
let routes = 0;
class El {
  constructor(tag) { Object.assign(this, { tagName: tag, innerHTML: "", value: "", textContent: "", disabled: false,
    dataset: {}, style: {}, className: "", _on: {}, _q: {}, removed: false, after: null, nextElementSibling: null }); }
  addEventListener(t, f) { (this._on[t] = this._on[t] || []).push(f); }
  async fire(t) { for (const f of this._on[t] || []) await f({ target: this }); }
  querySelector(sel) { return this._q[sel] || (this._q[sel] = new El(sel)); }
  querySelectorAll() { return []; }
  insertAdjacentElement(pos, el) { this.after = el; return el; }
  remove() { this.removed = true; }
}
const ids = {};
const learns = Array.from({ length: sc.learns || 1 }, (_, i) => {
  const btn = new El("button"), msg = new El("span");
  btn.dataset = { q: encodeURIComponent(sc.question || ""), a: encodeURIComponent(sc.answer || ""), id: "lid" + (i + 1) };
  btn.nextElementSibling = msg;
  return { btn, msg };
});
const { btn: learn, msg } = learns[0];
const queues = {};
for (const [k, v] of Object.entries(sc.responses || {})) queues[k] = Array.isArray(v) ? v.slice() : [v];
const ctx = {
  window: {}, location: { search: "", hash: "" }, localStorage: { getItem: () => null, setItem() {} },
  navigator: {}, console, URL, JSON, Promise, Math, Date, Number, String, Array, Object, Set, RegExp, Error,
  Intl, isNaN, parseFloat, TextDecoder, encodeURIComponent, decodeURIComponent, setTimeout: (f) => { f(); return 0; },
  getComputedStyle: () => ({ getPropertyValue: () => "" }), route() { routes++; },
  document: { addEventListener() {}, createElement: (t) => { const el = new El(t); created.push(el); return el; },
              getElementById: (id) => (ids[id] = ids[id] || new El(id)),
              querySelectorAll: (sel) => (sel === ".expLearn" ? learns.map((l) => l.btn)
                : sel === ".expPreview" ? created.filter((el) => el.className.split(" ").includes("expPreview") && !el.removed)
                : []),
              documentElement: { classList: { toggle() {} }, dataset: {}, style: {} } },
  fetch: async (url, opts) => {
    const method = (opts && opts.method) || "GET";
    calls.push({ method, url, body: opts && opts.body ? JSON.parse(opts.body) : null });
    const q = queues[method + " " + url];
    const r = q && q.length ? (q.length > 1 ? q.shift() : q[0]) : undefined;
    if (r === undefined) return { ok: false, status: 404, text: async () => "nope" };
    if (r.__status) return { ok: false, status: r.__status, text: async () => JSON.stringify(r.body) };
    // the question stream: the whole result as one {"done"} line, the way the server ends it
    let left = [new TextEncoder().encode(JSON.stringify({ done: r }) + "\n")];
    return { ok: true, json: async () => r,
             body: { getReader: () => ({ read: async () => (left.length ? { value: left.pop() } : { done: true }) }) } };
  },
};
vm.createContext(ctx);
vm.runInContext([apiJs, askJs, aiJs, recsJs].map((f) => fs.readFileSync(f, "utf8")).join("\n") +
  "\nthis.renderAi = renderAi; this.renderRecs = renderRecs; this.sourcesCard = sourcesCard;", ctx);
const byId = (id) => ctx.document.getElementById(id);
(async () => {
  const out = {};
  for (const [op, arg, idx] of sc.steps) {
    if (op === "card") out.card = ctx.sourcesCard(arg);
    if (op === "renderAi") { const root = new El("main"); await ctx.renderAi(root); }
    if (op === "renderRecs") { const root = new El("main"); await ctx.renderRecs(root); out.recs = root.innerHTML; }
    if (op === "ask") { byId("aiPrompt").value = arg; await byId("aiAsk").fire("click"); out.aiOut = byId("aiOut").innerHTML; }
    if (op === "recsAsk") { await byId("aiOpBtn").fire("click"); out.aiOpOut = byId("aiOpOut").innerHTML; }
    // ["learn", i], ["edit", text, i], ["save", i], ["discard", i]: i is the log entry index (default 0)
    const at = (i) => learns[i || 0];
    if (op === "learn") await at(arg).btn.fire("click");
    if (op === "edit") at(idx).msg.after.querySelector("textarea").value = arg;
    if (op === "save") await at(arg).msg.after.querySelector(".expSave").fire("click");
    if (op === "discard") await at(arg).msg.after.querySelector(".expDiscard").fire("click");
  }
  const boxOf = ({ msg: m }) => m.after && { removed: m.after.removed, html: m.after.innerHTML,
    text: m.after.querySelector("textarea").value, note: m.after.querySelector(".expPrevMsg").textContent };
  Object.assign(out, { calls, routes, msg: msg.textContent, learnDisabled: learn.disabled, box: boxOf(learns[0]),
    boxes: learns.map(boxOf), msgs: learns.map((l) => l.msg.textContent) });
  console.log(JSON.stringify(out));
})().catch((e) => console.log(JSON.stringify({ error: String(e.stack || e) })));
"""

AI_CONFIG = {"ai_mode": "local", "local": {"online": True, "model": "qwen"}, "cloud": {"online": False, "hint": ""}}


def run(tmp_path, steps, responses=None, **extra):
    (tmp_path / "run.js").write_text(RUNNER, encoding="utf-8")
    sc = dict(extra, steps=steps, responses=responses or {})
    (tmp_path / "scenario.json").write_text(json.dumps(sc), encoding="utf-8")
    out = subprocess.run(["node", str(tmp_path / "run.js"), str(STATIC / "api.js"), str(STATIC / "ask.js"),
                          str(STATIC / "views" / "ai.js"),
                          str(STATIC / "views" / "recs.js"), str(tmp_path / "scenario.json")],
                         capture_output=True, text=True, timeout=30, cwd=tmp_path)
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert "error" not in got, got.get("error")
    return got


def lessons_posted(got):
    """POST /api/experience bodies in order (the render GETs don't matter here)."""
    return [c["body"] for c in got["calls"] if c["method"] == "POST" and c["url"] == "/api/experience"]


def test_sources_card_escapes_every_field_and_has_no_links(tmp_path):
    card = run(tmp_path, [["card", [{"source": XSS, "ref": XSS, "date": XSS, "score": 0.9}]]])["card"]
    assert "<img" not in card and card.count(XSS_ESC) == 3
    assert "<a " not in card and "href" not in card
    assert card.startswith("<details") and " open" not in card      # collapsed: evidence to look at
    assert "Sources (1)" in card


def test_sources_card_shows_at_most_eight_and_skips_garbage(tmp_path):
    many = [{"source": "goal", "ref": f"r{i}", "date": "2026-10-01"} for i in range(10)]
    got = run(tmp_path, [["card", many + [None, "x", 7]]])["card"]
    assert "Sources (10)" in got and got.count("<li>") == 8 and "and 2 more" in got
    assert "goal · r0 · 2026-10-01" in got and "r8" not in got
    for empty in (None, [], "sources", {"source": "goal"}, [None]):
        assert run(tmp_path, [["card", empty]])["card"] == ""
    # no date or ref: no empty separators
    assert "<li>experience</li>" in run(tmp_path, [["card", [{"source": "experience", "ref": ""}]]])["card"]


def test_ai_answer_shows_escaped_sources_next_to_unsourced_numbers(tmp_path):
    ask = {"mode": "local", "local": {"ok": True, "text": "answer", "label": "qwen"}, "best": "answer",
           "log_id": "l1", "unsourced_numbers": ["123"],
           "sources": [{"source": "note:analyses", "ref": XSS, "date": "2026-10-20", "score": 0.5}]}
    got = run(tmp_path, [["renderAi"], ["ask", "how big is my buffer?"]],
              {"GET /api/llm/config": AI_CONFIG, "POST /api/llm/ask/stream": ask})
    out = got["aiOut"]
    assert "Sources (1)" in out and "note:analyses · " + XSS_ESC + " · 2026-10-20" in out
    assert "<img" not in out
    assert out.index("Numbers not found") < out.index("Sources (1)")


def test_recommendation_opinion_renders_sources_when_present(tmp_path):
    base = {"GET /api/recommendation": {"items": [], "history": []}, "GET /api/recommendation/xtb": {"items": []},
            "GET /api/actions": {"actions": [], "done_count": 0, "total_actual_impact": 0}}
    stored = {"text": "opinion", "at": "2026-10-25", "by": "local", "sources": [{"source": XSS, "ref": "r", "date": ""}]}
    fresh = dict(stored, sources=[{"source": "goal", "ref": XSS, "date": "2026-10-25"}])
    got = run(tmp_path, [["renderRecs"], ["recsAsk"]],
              dict(base, **{"GET /api/recommendation/ai": stored, "POST /api/recommendation/ai": fresh}))
    assert XSS_ESC + " · r" in got["recs"] and "<img" not in got["recs"]
    assert "goal · " + XSS_ESC + " · 2026-10-25" in got["aiOpOut"] and "<img" not in got["aiOpOut"]
    # an old stored opinion without the sources field: no card, no error
    old = run(tmp_path, [["renderRecs"]], dict(base, **{"GET /api/recommendation/ai": {"text": "opinion", "at": "", "by": ""}}))
    assert "Sources" not in old["recs"]


def test_learn_click_previews_without_saving_and_discard_saves_nothing(tmp_path):
    prev = {"ok": True, "preview": True, "lesson": XSS + " Compare the loan rate with the after-tax return."}
    got = run(tmp_path, [["renderAi"], ["learn"], ["discard"]], {"POST /api/experience": prev}, question="q?", answer="a.")
    assert lessons_posted(got) == [{"question": "q?", "answer": "a.", "preview": True}]
    assert got["box"]["removed"] and got["msg"] == "discarded, nothing saved" and not got["learnDisabled"]
    assert got["routes"] == 0       # nothing saved, so nothing to redraw
    # the model's lesson lands in the textarea as a value, not as preview markup
    assert got["box"]["text"] == prev["lesson"] and "<img" not in got["box"]["html"] and "Save" in got["box"]["html"]


def test_save_sends_the_user_edited_lesson(tmp_path):
    prev = {"ok": True, "preview": True, "lesson": "Lesson from the model, to fix."}
    got = run(tmp_path, [["renderAi"], ["learn"], ["edit", "  Lesson fixed by the user.  "], ["save"]],
              {"POST /api/experience": [prev, {"ok": True, "lesson": "Lesson fixed by the user."}]},
              question="q?", answer="a.")
    assert lessons_posted(got) == [
        {"question": "q?", "answer": "a.", "preview": True},
        {"question": "q?", "lesson": "Lesson fixed by the user.", "log_id": "lid1"}]
    assert got["box"]["removed"] and got["msg"] == "✅ learned" and got["routes"] == 1


def test_empty_or_rejected_lesson_keeps_the_preview_open(tmp_path):
    prev = {"ok": True, "preview": True, "lesson": "Lesson from the model, to fix."}
    empty = run(tmp_path, [["renderAi"], ["learn"], ["edit", "   "], ["save"]], {"POST /api/experience": prev})
    assert len(lessons_posted(empty)) == 1 and empty["box"]["note"] == "empty lesson, nothing to save"
    rejected = {"__status": 400, "body": {"ok": False, "error": "empty, too short or NONE: nothing saved"}}
    got = run(tmp_path, [["renderAi"], ["learn"], ["edit", "NONE"], ["save"]], {"POST /api/experience": [prev, rejected]})
    assert not got["box"]["removed"] and got["box"]["note"] == "not saved: empty, too short or NONE: nothing saved"
    assert got["box"]["text"] == "NONE"     # a 400 without a proposal: the user's text stays in the field


def test_trimmed_lesson_comes_back_for_reapproval_not_saved_silently(tmp_path):
    """409: sanitizing would trim the approved text. The proposal goes into the field, and the save
    happens only after a second Save, with the text the user saw."""
    prev = {"ok": True, "preview": True, "lesson": "Lesson from the model, to fix."}
    edited = "Keep a buffer of three salaries. Put the rest into bonds etc."
    proposal = "Keep a buffer of three salaries."
    conflict = {"__status": 409, "body": {"ok": False, "lesson": proposal, "error": "after trimming to full sentences "
                                          "the lesson reads as in the field: check it and save again"}}
    responses = {"POST /api/experience": [prev, conflict, {"ok": True, "lesson": proposal}]}
    steps = [["renderAi"], ["learn"], ["edit", edited], ["save"]]
    first = run(tmp_path, steps, responses, question="q?", answer="a.")
    assert not first["box"]["removed"] and first["box"]["text"] == proposal and first["routes"] == 0
    assert first["box"]["note"].startswith("not saved: after trimming")
    got = run(tmp_path, steps + [["save"]], responses, question="q?", answer="a.")
    assert [p.get("lesson") for p in lessons_posted(got)] == [None, edited, proposal]
    assert got["box"]["removed"] and got["msg"] == "✅ learned" and got["routes"] == 1


def test_saving_one_preview_does_not_wipe_another_open_one(tmp_path):
    """route() after a save would redraw the tab and wipe the second preview with its unsaved edit."""
    prev = {"ok": True, "preview": True, "lesson": "Lesson from the model, to fix."}
    responses = {"POST /api/experience": [prev, prev, {"ok": True, "lesson": "Lesson from the model, to fix."}]}
    steps = [["renderAi"], ["learn", 0], ["learn", 1], ["edit", "My edit in the second preview.", 1], ["save", 0]]
    got = run(tmp_path, steps, responses, learns=2)
    assert got["boxes"][0]["removed"] and not got["boxes"][1]["removed"] and got["routes"] == 0
    assert got["boxes"][1]["text"] == "My edit in the second preview." and got["msgs"][0] == "✅ learned"
    # the last preview closed: now the view refreshes the lesson list, once
    done = run(tmp_path, steps + [["discard", 1]], responses, learns=2)
    assert done["boxes"][1]["removed"] and done["routes"] == 1


def test_server_without_preview_is_reported_not_faked(tmp_path):
    """A server from before the change ignores preview and saves at once: the UI must not show a preview."""
    got = run(tmp_path, [["renderAi"], ["learn"]], {"POST /api/experience": {"ok": True, "lesson": "Saved at once."}})
    assert got["box"] is None and "restart the app" in got["msg"]
