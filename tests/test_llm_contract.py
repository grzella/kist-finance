"""LLM contract tests — a new kind of test for the AI surface.

The model's output is non-deterministic and often unavailable, so we don't assert
*what* it says. Instead we **mock the model and assert the invariants the app
guarantees around it** — the harness contract, which the book (AI Agents in Depth)
frames as "the harness is the real product." These stay deterministic and fast
while still exercising the integration:

  1. Graceful degradation — every AI feature must return a well-formed "offline"
     result when the model is down (kist's ethos: the AI is never *required*).
  2. The shared pipeline (`_ai_answer`) always logs and always yields a `best`.
  3. Structured generation never corrupts saved state (a failed brief keeps the
     last good one).

Run: python -m pytest tests/test_llm_contract.py -q
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))


def test_ai_answer_degrades_gracefully_when_offline(client, monkeypatch):
    """Model fully offline → no crash, a structured result, and it's still logged."""
    import app, llm_local, llm_cloud, llm_log
    monkeypatch.setattr(llm_local, "chat", lambda *a, **k: None)
    monkeypatch.setattr(llm_local, "chat_with_tools", lambda *a, **k: None)
    monkeypatch.setattr(llm_cloud, "chat", lambda *a, **k: None)
    out = app._ai_answer("a question with the model down", use_rag=False)
    assert out["local"]["ok"] is False           # degraded, not crashed
    assert "best" in out                          # the contract field always exists
    # observability holds even when the model is unavailable
    assert any(e["prompt"] == "a question with the model down" for e in llm_log.recent(5))


def test_ai_answer_logs_and_returns_best(client, monkeypatch):
    """When the model answers, `best` carries it and the call is recorded."""
    import app, llm_local, llm_log
    monkeypatch.setattr(llm_local, "chat", lambda *a, **k: "the answer")
    monkeypatch.setattr(llm_local, "chat_with_tools", lambda *a, **k: None)
    before = llm_log.stats()["total"]
    out = app._ai_answer("what should I do?", use_rag=False)
    assert out["local"]["ok"] is True and out["best"] == "the answer"
    assert llm_log.stats()["total"] == before + 1


def test_unsourced_numbers_go_to_a_field_not_into_text_or_log(client, monkeypatch):
    """An unsourced number comes back in `unsourced_numbers`; the `best` text and llm_log stay clean."""
    import app, llm_local, llm_log
    monkeypatch.setattr(llm_local, "chat", lambda *a, **k: "It comes to about 4 321,55")
    monkeypatch.setattr(llm_local, "chat_with_tools", lambda *a, **k: None)
    out = app._ai_answer("how much will it be?", use_rag=False)
    assert out["unsourced_numbers"] == ["4 321,55"]
    assert out["best"] == "It comes to about 4 321,55"
    row = next(e for e in llm_log.recent(5) if e["prompt"] == "how much will it be?")
    assert row["local_text"] == "It comes to about 4 321,55"


def test_recommendation_opinion_stores_unsourced_numbers(client, monkeypatch):
    """The stored recommendation opinion carries `unsourced_numbers`, so the view can show them."""
    import app
    monkeypatch.setattr(app, "_ai_answer", lambda *a, **k: {
        "mode": "local", "rag_used": False, "best": "I agree", "synthesis": None,
        "cloud": None, "unsourced_numbers": ["4 321,55"]})
    r = client.post("/api/recommendation/ai").get_json()
    assert r["unsourced_numbers"] == ["4 321,55"]
    assert client.get("/api/recommendation/ai").get_json()["unsourced_numbers"] == ["4 321,55"]


def test_failed_brief_never_overwrites_a_saved_one(client, monkeypatch):
    """A failed generation must not wipe the last good brief (offline resilience)."""
    import market, planner, llm_local
    planner.set_settings({"analysis_market_brief_daily": '{"headline": "kept"}'})
    monkeypatch.setattr(market, "_brief_facts", lambda days: ["AAPL close 100"])
    monkeypatch.setattr(llm_local, "chat_json", lambda *a, **k: None)  # model offline
    r = market.generate_brief("daily")
    assert r["ok"] is False
    assert planner.get_setting("analysis_market_brief_daily") == '{"headline": "kept"}'


def test_ai_mode_only_local_never_calls_cloud(client, monkeypatch):
    """In the default 'local' mode the cloud model must never be invoked (privacy
    invariant: nothing leaves the machine unless the user opts into 'both')."""
    import app, planner, llm_local, llm_cloud
    planner.set_settings({"ai_mode": "local"})
    called = {"cloud": False}

    def _cloud(*a, **k):
        called["cloud"] = True
        return "SHOULD NOT BE CALLED"

    monkeypatch.setattr(llm_cloud, "chat", _cloud)
    monkeypatch.setattr(llm_local, "chat", lambda *a, **k: "local only")
    monkeypatch.setattr(llm_local, "chat_with_tools", lambda *a, **k: None)
    out = app._ai_answer("stay local", use_rag=False)
    assert called["cloud"] is False and out["best"] == "local only"


class _FakeResp:
    """Stand-in for a llama-server response: no LLM server in tests."""
    def __init__(self, body):
        import json
        self._raw = json.dumps(body).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_server(monkeypatch, usage):
    import llm_local
    body = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
    if usage is not None:
        body["usage"] = usage
    monkeypatch.setattr(llm_local.urllib.request, "urlopen", lambda *a, **k: _FakeResp(body))
    monkeypatch.setattr(llm_local, "_MODEL_NAME", "fake")


def test_llm_log_stores_caller_latency_and_tokens(client, monkeypatch):
    """An entry carries the calling function, the pipeline time and the tokens from llama.cpp `usage`."""
    import app, llm_log
    _fake_server(monkeypatch, {"prompt_tokens": 12, "completion_tokens": 5})
    app._ai_answer("question with tokens", use_rag=False, caller="test_caller")
    row = next(e for e in llm_log.recent(10) if e["prompt"] == "question with tokens")
    assert row["caller"] == "test_caller"
    assert row["tokens_in"] == 12 and row["tokens_out"] == 5 and row["llm_calls"] == 1
    assert row["duration_ms"] >= 0
    by = {r["caller"]: r for r in llm_log.stats_by_caller()}
    assert by["test_caller"]["tokens_in"] >= 12


def test_llm_log_tokens_are_null_when_server_returns_no_usage(client, monkeypatch):
    """A server without `usage`: tokens are NULL (not 0), time and call count stay."""
    import app, llm_log
    _fake_server(monkeypatch, None)
    app._ai_answer("question without usage", use_rag=False, caller="test_caller")
    row = next(e for e in llm_log.recent(10) if e["prompt"] == "question without usage")
    assert row["tokens_in"] is None and row["tokens_out"] is None
    assert row["llm_calls"] == 1


def test_llm_log_migration_keeps_old_rows(client):
    """A database from before tracing: ALTER adds the columns, the old entry survives with NULLs."""
    import engine_bridge as eb, llm_log
    eb._exec("alter table llm_log rename to llm_log_keep")
    eb._exec("""create table llm_log (id text primary key, ts text not null, mode text, prompt text,
        rag_used integer default 0, local_ok integer, local_text text, cloud_ok integer,
        cloud_text text, synthesis_text text, rating integer, lessons text)""")
    eb._exec("insert into llm_log (id, ts, prompt) values ('old1', '2026-01-01T00:00:00', 'old question')")
    llm_log._MIGRATED = False
    try:
        row = next(e for e in llm_log.recent(5) if e["id"] == "old1")
        assert row["caller"] is None and row["duration_ms"] is None and row["tokens_in"] is None
        assert llm_log.stats_by_caller() == [
            {"caller": "unknown", "n": 1, "avg_ms": None, "max_ms": None, "tokens_in": 0, "tokens_out": 0}]
    finally:
        eb._exec("drop table llm_log")
        eb._exec("alter table llm_log_keep rename to llm_log")
        llm_log._MIGRATED = True


# --- Qwen3 thinking: the payload flag, <think> blocks in content, the model name ---

def _answer(text, finish="stop"):
    return {"choices": [{"message": {"content": text}, "finish_reason": finish}]}


def _think_server(monkeypatch, bodies):
    """llama-server stub posing as Qwen3: records the sent payloads and answers with `bodies`
    in turn (repeating the last one). Returns the payload list for assertions."""
    import llm_local
    sent = []

    def fake(req, timeout=None):
        if req.data is None:  # GET /models probe
            return _FakeResp({"data": [{"id": "Qwen3-8B"}]})
        sent.append(json.loads(req.data))
        return _FakeResp(bodies[min(len(sent), len(bodies)) - 1])

    monkeypatch.setattr(llm_local.urllib.request, "urlopen", fake)
    monkeypatch.setattr(llm_local, "_MODEL_NAME", "Qwen3-8B")
    monkeypatch.setattr(llm_local, "LAST_ERROR", "")
    return sent


def test_model_name_reprobes_until_the_server_answers(monkeypatch):
    """The first probe with llama-server down does not latch an empty name: once the server is
    up, the second probe sees Qwen3 and /no_think works again without restarting the app."""
    import llm_local
    monkeypatch.setattr(llm_local, "_MODEL_NAME", None)
    state = {"online": False}

    def fake(req, timeout=None):
        if not state["online"]:
            raise OSError("connection refused")
        return _FakeResp({"data": [{"id": "Qwen3-8B"}]})

    monkeypatch.setattr(llm_local.urllib.request, "urlopen", fake)
    assert llm_local._model_name() == ""
    assert llm_local._think_suffix("question", False) == "question"
    state["online"] = True
    assert llm_local._model_name() == "Qwen3-8B"
    assert llm_local._think_suffix("question", False) == "question /no_think"


def test_chat_sends_enable_thinking_and_defaults_to_off(monkeypatch):
    """chat() by default and with think=False sends chat_template_kwargs.enable_thinking=False
    (plus the /no_think soft switch); think=None sends no key and appends no switch."""
    import llm_local
    sent = _think_server(monkeypatch, [_answer("ok")])
    assert llm_local.chat("question") == "ok"
    assert sent[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent[-1]["messages"][-1]["content"] == "question /no_think"
    llm_local.chat("question", think=False)
    assert sent[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    llm_local.chat("question", think=True)
    assert sent[-1]["chat_template_kwargs"] == {"enable_thinking": True}
    llm_local.chat("question", think=None)
    assert "chat_template_kwargs" not in sent[-1]
    assert sent[-1]["messages"][-1]["content"] == "question"


def test_chat_with_tools_sends_enable_thinking_in_every_round(monkeypatch):
    """The flag goes in EVERY round's payload (after a tool message the /no_think from the user
    turn no longer protects), and <think> blocks vanish from the history and the answer; tool_calls stay."""
    import llm_local
    sent = _think_server(monkeypatch, [
        {"choices": [{"message": {"role": "assistant", "content": "<think>let me check</think>",
                                  "tool_calls": [{"id": "c1", "type": "function", "function": {
                                      "name": "query_db", "arguments": '{"sql": "select 2 as v"}'}}]}}]},
        {"choices": [{"message": {"role": "assistant", "content": "<think>counting</think>\nThe value is 2"}}]},
    ])
    tools = [{"type": "function", "function": {"name": "query_db", "parameters": {}}}]
    got = llm_local.chat_with_tools("what is v?", tools,
                                    {"query_db": lambda sql="": {"ok": True, "rows": [{"v": 2}]}})
    assert got == "The value is 2"
    assert len(sent) == 2
    assert all(p["chat_template_kwargs"] == {"enable_thinking": False} for p in sent)
    assistant = next(m for m in sent[1]["messages"] if m.get("role") == "assistant")
    assert assistant["content"] is None and assistant["tool_calls"][0]["id"] == "c1"


def test_chat_strips_closed_think_block(monkeypatch):
    """A server without --reasoning-format leaves thinking in content: the user gets only the answer."""
    import llm_local
    _think_server(monkeypatch, [_answer("<think>abc</think>Answer")])
    assert llm_local.chat("question") == "Answer"
    assert llm_local.LAST_ERROR == ""


def test_chat_stuck_in_thinking_returns_none_with_reason(monkeypatch):
    """An unclosed <think> is an answer eaten by thinking: None and a readable reason,
    not reasoning notes posing as the answer."""
    import llm_local
    _think_server(monkeypatch, [_answer("<think>abc", finish="length")])
    assert llm_local.chat("question") is None
    assert "<think>" in llm_local.LAST_ERROR


def test_strip_think_helper_edge_cases():
    import llm_local
    assert llm_local._strip_think("<think>a</think>\n\n<think>b</think> x ") == "x"
    assert llm_local._strip_think("<think>\n\n</think>\n\nText") == "Text"
    # a literal tag in the middle of an answer is not cut-off thinking; cut-off starts with <think>
    assert llm_local._strip_think("Tag <think> in the answer") == "Tag <think> in the answer"
    assert llm_local._strip_think("\n<think>cut-off reasoning") is None
    assert llm_local._strip_think("   ") is None
    assert llm_local._strip_think(None) is None


def test_chat_with_tools_last_round_answers_without_tools(monkeypatch):
    """A model calling query_db in every round returned None and the app answered without the data
    it had collected: the last round goes with tool_choice none, and calls from it are ignored."""
    import llm_local
    call = {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "query_db", "arguments": '{"sql": "select 1"}'}}]}}]}
    last = {"choices": [{"message": {"role": "assistant", "content": "From the data: 1", "tool_calls": [
        {"id": "d", "type": "function", "function": {"name": "query_db", "arguments": "{}"}}]}}]}
    sent = _think_server(monkeypatch, [call, call, last])
    tools = [{"type": "function", "function": {"name": "query_db", "parameters": {}}}]
    ran = []
    got = llm_local.chat_with_tools("how many?", tools, {"query_db": lambda sql="": ran.append(sql) or {"ok": True}},
                                    max_rounds=3)
    assert got == "From the data: 1"
    assert [p.get("tool_choice") for p in sent] == [None, None, "none"]
    assert len(ran) == 2   # the call from the last round was not run


def _sse(*events):
    return [("data: " + json.dumps(e) + "\n").encode() for e in events] + [b"data: [DONE]\n"]


def test_stream_assembles_text_tool_calls_and_usage():
    """The SSE stream yields the same shape as a non-streamed response, with content in pieces."""
    import llm_local
    seen = []
    out = llm_local._read(_sse(
        {"choices": [{"delta": {"content": "You have "}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "query_db", "arguments": '{"sql":'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"select 1"}'}}]}}]},
        {"choices": [{"delta": {"content": "1200"}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}), seen.append)
    msg = out["choices"][0]["message"]
    assert seen == ["You have ", "1200"] and msg["content"] == "You have 1200"
    assert msg["tool_calls"][0]["function"] == {"name": "query_db", "arguments": '{"sql":"select 1"}'}
    assert out["choices"][0]["finish_reason"] == "tool_calls" and out["usage"]["completion_tokens"] == 3


def test_stream_never_shows_thinking():
    """A <think> block never reaches the screen, neither in opening pieces nor whole."""
    import llm_local
    seen = []
    llm_local._read(_sse(*({"choices": [{"delta": {"content": c}}]}
                           for c in ("<th", "ink>counting", "</think>", "Yes."))), seen.append)
    assert "".join(seen) == "Yes."


def test_ask_stream_sends_deltas_then_full_result(client, monkeypatch):
    import llm_local

    def tools(*a, on_delta=None, **k):
        on_delta("ans")
        on_delta("wer")
        return "answer"
    monkeypatch.setattr(llm_local, "chat_with_tools", tools)
    r = client.post("/api/llm/ask/stream", json={"prompt": "stream?", "rag": False})
    events = [json.loads(line) for line in r.get_data(as_text=True).splitlines()]
    assert [e["delta"] for e in events if "delta" in e] == ["ans", "wer"]
    assert events[-1]["done"]["best"] == "answer" and events[-1]["done"]["log_id"]


def test_follow_up_and_view_facts_reach_the_model(client, monkeypatch):
    """A follow-up carries the previous turn, a question from a view the numbers the app computed."""
    import llm_local
    got = {}

    def tools(ask, *a, history=None, **k):
        got.update(ask=ask, history=history)
        return "ok"
    monkeypatch.setattr(llm_local, "chat_with_tools", tools)
    client.post("/api/llm/ask", json={"prompt": "and a year ago?", "rag": False, "view": "wealth",
                                      "prev": {"q": "how much do I have?", "a": "You have 5."}})
    assert [m["content"] for m in got["history"]] == ["how much do I have?", "You have 5."]
    assert "FACTS FROM THE WEALTH VIEW" in got["ask"] and got["ask"].endswith("Question: and a year ago?")


def test_no_answer_carries_a_reason(client, monkeypatch):
    import app, llm_local
    monkeypatch.setattr(llm_local, "chat_with_tools", lambda *a, **k: None)
    monkeypatch.setattr(llm_local, "chat", lambda *a, **k: None)
    monkeypatch.setattr(llm_local, "LAST_ERROR", "URLError: <urlopen error [Errno 61] Connection refused>")
    out = app._ai_answer("question", use_rag=False)
    assert "not running" in out["local"]["error"]


def test_background_calls_are_logged_but_not_counted_as_questions(client, monkeypatch):
    """Brief and radar leave time and the error reason, while question counts and the tab list skip them."""
    import llm_local, llm_log
    monkeypatch.setattr(llm_local, "LAST_ERROR", "finish_reason=length")
    before = llm_log.stats()["total"]
    assert llm_log.timed("risk_radar", lambda: None) is None
    assert llm_log.stats()["total"] == before
    assert all(e["caller"] != "risk_radar" for e in llm_log.recent(50))
    row = next(r for r in llm_log.stats_by_caller() if r["caller"] == "risk_radar")
    assert row["n"] >= 1 and row["avg_ms"] is not None
