"""Prompt budget and stability of the /api/llm/ask path (local model with the query_db tool).

Invariants around llama-server (--ctx-size 16384, --parallel 1, default cache_prompt):
  1. the request prefix (system prompt and the tool with the schema) is byte-identical for
     two different questions, so the server recomputes only the RAG context and the question;
  2. the _tokens estimate does not go below the real Qwen3 token count (pinned counts);
  3. the worst case of the tool loop (several calls per round, a model turn filled up to
     max_tokens, big results, a question close to MAX_PROMPT_CHARS) fits the context with
     room for the answer, and every result reaches the model as whole JSON with truncated;
  4. the fallback path without the tool carries no schema and has the same answer limit.
Point 3 counts the request on its own (text through _tokens, the Qwen3 template with pinned
counts), not with ask_local's bookkeeping, so together with point 2 it checks the model's
context, not just the budget's consistency.

llama-server is always a stub (monkeypatch urllib.request.urlopen in llm_local).
"""
import json
from datetime import date

import pytest


class _Resp:
    def __init__(self, body):
        self._raw = json.dumps(body).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _server(monkeypatch, calls_per_round=0, rounds=0, sql="select 1 as x", content=None):
    """llama-server stub: records (bytes, payload) of every /chat/completions. For the first
    `rounds` tool rounds it answers with `calls_per_round` query_db calls preceded by the
    content `content`, then with text."""
    import llm_local
    sent = []

    def fake(req, timeout=None):
        if req.data is None:  # GET /models probe
            return _Resp({"data": [{"id": "Qwen3-8B"}]})
        payload = json.loads(req.data)
        sent.append((req.data, payload))
        done = sum(1 for m in payload["messages"] if m.get("role") == "assistant")
        if "tools" in payload and done < rounds:
            return _Resp({"choices": [{"finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": content, "tool_calls": [
                    {"id": f"c{done}-{j}", "type": "function", "function": {
                        "name": "query_db", "arguments": json.dumps({"sql": sql})}}
                    for j in range(calls_per_round)]}}]})
        return _Resp({"choices": [{"finish_reason": "stop",
                                   "message": {"role": "assistant", "content": "Answer."}}]})

    monkeypatch.setattr(llm_local.urllib.request, "urlopen", fake)
    monkeypatch.setattr(llm_local, "_MODEL_NAME", "Qwen3-8B")
    return sent


def _hits(tag):
    return [{"source": "goals", "ref": f"{tag}-{i}", "text": f"Goal {tag} number {i}: 12 000 by 2027",
             "score": 1.0, "date": "2026-10-01"} for i in range(3)]


def test_prefix_is_byte_stable_between_two_questions(client, monkeypatch):
    """Two different questions: the system prompt and the tool identical to the byte (the Qwen3
    template puts them before the user turn), the request JSON identical up to the user turn
    content, and that starts with the same RAG header; only what follows it differs."""
    import app, planner, rag
    planner.set_settings({"ai_mode": "local"})
    monkeypatch.setattr(rag, "reindex", lambda: None)
    monkeypatch.setattr(rag, "search", lambda q, k=5: _hits("a" if "cushion" in q else "b"))
    sent = _server(monkeypatch)
    app._ai_answer("Will my emergency cushion last half a year?", caller="test_prefix")
    first_a = sent[0]
    app._ai_answer("Overpay the mortgage or invest in an ETF?", caller="test_prefix")
    first_b = sent[1]
    (raw_a, pa), (raw_b, pb) = first_a, first_b
    assert "tools" in pa, "the tool path did not run (empty schema?)"
    assert json.dumps(pa["tools"]).encode() == json.dumps(pb["tools"]).encode()
    assert pa["messages"][0] == pb["messages"][0] and pa["messages"][0]["role"] == "system"
    assert {k: v for k, v in pa.items() if k != "messages"} == \
           {k: v for k, v in pb.items() if k != "messages"}
    cut = raw_a.index(b'{"role": "user"')
    assert raw_b.index(b'{"role": "user"') == cut and raw_a[:cut] == raw_b[:cut]
    ua, ub = pa["messages"][1]["content"], pb["messages"][1]["content"]
    fence = ua.index(rag._RAG_DELIM) + len(rag._RAG_DELIM)
    assert ua[:fence] == ub[:fence] and ua != ub
    # nothing that changes from day to day in the fixed part
    fixed = json.dumps(pa["tools"], ensure_ascii=False) + pa["messages"][0]["content"]
    assert date.today().isoformat() not in fixed


# Real Qwen3 token counts (Qwen2/Qwen3 BPE: 151643 tokens plus Qwen3 special tokens), counted
# with the model's tokenizer. The samples are where the old estimate (digits plus the rest / 3)
# came in too low: a row with a UUID, Polish names and a timestamp, a bare UUID, a row with
# numbers and dates, Polish prose (non-ASCII text is the worst case for the estimate, so the
# samples stay as measured). When the model changes, check on a live server:
#   curl -s localhost:8080/tokenize -d '{"content": "..."}' | jq '.tokens | length'
_QWEN3_TOKENS = [
    ('{"id": "323e3f26-1457-4948-a9e4-e602c00fefa2", "name": "Pozycja wydatku nr 0: żłobek, '
     'środki czystości, opłaty", "category": "", "payer": "wspólne", "essential": 1, "currency": '
     '"PLN", "archived": 0, "entity": "moje", "invoice": 0, "billing": "monthly", "created_at": '
     '"2026-10-25T09:28:54"}', 144),
    ('{"id": "0085de34-89bc-4dc2-82f5-607e3bd29dae"}', 35),
    ('{"date": "2026-10-25", "net_worth": 545000.0, "assets": 865000.0, "debt": 320000.0, '
     '"liquid": 245000.0, "invested": 190000.0, "retirement": 45000.0, "cash": 55000.0, "rsu": '
     '60000.0, "real_estate": 300000.0, "created_at": "2026-10-25T09:49:59"}', 162),
    ("Zastanawiam się, czy powinienem nadpłacić kredyt hipoteczny, skoro oprocentowanie wynosi "
     "teraz 7,2% rocznie, a na koncie oszczędnościowym trzymam poduszkę w wysokości 45 000 zł.", 72),
]
# Qwen3 template (special tokens count one each): the system turn with the tool description, the
# user turn markers and the start of an answer without thinking; a model turn; the wrapping of one
# <tool_call> with a separator; the results turn and the wrapping of one <tool_response>.
_QWEN3_FIXED = 82 + 5 + 7
_QWEN3_TURN = 5
_QWEN3_CALL = 15
_QWEN3_RESULTS_TURN = 4
_QWEN3_RESULT = 4


def test_token_estimate_is_not_below_qwen3():
    """The estimate ask_local budgets with does not undercount real Qwen3 tokens: with an
    undercount a request with several big results went past the context (an answer cut off after
    about 230 tokens, or the request rejected and chat() without database data)."""
    import ai_answer
    for text, real in _QWEN3_TOKENS:
        assert ai_answer._tokens(text) >= real, (real, ai_answer._tokens(text), text[:50])


def _request_tokens(payload):
    """Request tokens counted independently of ask_local's bookkeeping: every text through _tokens
    (pinned above to real counts), the Qwen3 template with pinned counts."""
    import ai_answer as aa
    msgs = payload["messages"]
    total = _QWEN3_FIXED + aa._tokens(msgs[0]["content"])
    total += aa._tokens("\n".join(json.dumps(t, ensure_ascii=False) for t in payload["tools"]))
    for i, m in enumerate(msgs[1:], 1):
        if m["role"] == "user":
            total += aa._tokens(m["content"])
        elif m["role"] == "assistant":
            total += _QWEN3_TURN + _turn_tokens(m)
        elif m["role"] == "tool":
            total += _QWEN3_RESULT + aa._tokens(m["content"])
            if msgs[i - 1]["role"] != "tool":
                total += _QWEN3_RESULTS_TURN
    return total


def _turn_tokens(msg):
    """A model turn: content and calls; the server cuts it to max_tokens."""
    import ai_answer as aa
    return aa._tokens(msg.get("content") or "") + sum(
        _QWEN3_CALL + aa._tokens(c["function"]["arguments"]) for c in msg.get("tool_calls") or [])


# 40 rows of ~200 digits: a ~9 000 character result, almost a token per character (worst for the budget)
_BIG_SQL = ("with r(n) as (select 1 union all select n+1 from r where n < 40) "
            "select n, printf('%0200d', n) as pad from r")
_PROSE = ("I wonder whether to overpay the mortgage, since the interest rate is 7.2% a year "
          "and I keep my cushion in a savings account. ")


def _filled(calls):
    """Content before `calls` _BIG_SQL calls sized so the model turn reaches max_tokens:
    the worst case of what goes back into the history besides the results."""
    import ai_answer
    calls_cost = calls * (_QWEN3_CALL + ai_answer._tokens(json.dumps({"sql": _BIG_SQL})))
    text = ""
    while ai_answer._tokens(text + _PROSE) + calls_cost + 1 <= ai_answer.ANSWER_TOKENS:
        text += _PROSE
    return text or None


@pytest.mark.parametrize("calls", [1, 3, 8])
def test_worst_case_tool_loop_fits_the_context(client, monkeypatch, calls):
    """A MAX_PROMPT_CHARS question, a full RAG context, 4 rounds of `calls` calls returning
    ~9 000 characters, every model turn filled with content up to max_tokens, calls also after a
    refusal (a model that ignores it): every request fits CTX_TOKENS together with the answer,
    every result is whole JSON up to TOOL_RESULT_CHARS with truncated when rows were cut, and the
    full refusal reason goes only once."""
    import ai_answer, app, finance_prompt
    content = _filled(calls)
    sent = _server(monkeypatch, calls_per_round=calls, rounds=ai_answer.MAX_ROUNDS,
                   sql=_BIG_SQL, content=content)
    rag_ctx = ("A note on family goals and expenses, 1 200 a month for daycare. " * 40)[:2600]
    ask = rag_ctx + "\n\nQuestion: " + (_PROSE * 200)[:app.MAX_PROMPT_CHARS]
    ai_answer.ask_local(ask, finance_prompt.SYSTEM)
    with_tools = [p for _, p in sent if "tools" in p]
    assert len(with_tools) == ai_answer.MAX_ROUNDS
    turns = [m for m in with_tools[-1]["messages"] if m["role"] == "assistant"]
    assert all(_turn_tokens(m) + 1 <= ai_answer.ANSWER_TOKENS for m in turns), "stub over max_tokens"
    results = [m["content"] for m in with_tools[-1]["messages"] if m["role"] == "tool"]
    assert len(results) == calls * (ai_answer.MAX_ROUNDS - 1)
    parsed = [json.loads(r) for r in results]   # no result is torn JSON
    assert all(len(r) <= ai_answer.TOOL_RESULT_CHARS for r in results)
    assert all(p.get("truncated") is True for p in parsed if p.get("ok"))
    refusals = [p for p in parsed if not p.get("ok")]
    # rows of ~220 characters, so empty rows are the token budget, not the character limit
    assert refusals or any(not p["rows"] for p in parsed), "the scenario did not reach the budget"
    assert all(p == {"ok": False} for p in refusals[1:]) and all("error" in p for p in refusals[:1])
    for p in with_tools:
        assert _request_tokens(p) + ai_answer.ANSWER_TOKENS <= ai_answer.CTX_TOKENS, _request_tokens(p)


def test_evidence_is_what_the_model_saw(client, monkeypatch):
    """tool_results (the evidence for unsourced_numbers) are exactly the cut results from the
    tool turns, not the full SELECT result whose rest the model never got."""
    import ai_answer, finance_prompt
    sent = _server(monkeypatch, calls_per_round=1, rounds=2, sql=_BIG_SQL)
    text, via_tools, sql_out = ai_answer.ask_local("how much do I have?", finance_prompt.SYSTEM)
    assert text == "Answer." and via_tools is True
    shown = [m["content"] for m in sent[-1][1]["messages"] if m["role"] == "tool"]
    assert len(shown) == 2 and sql_out == "\n".join(shown)
    assert all(json.loads(s)["truncated"] is True for s in shown)


def test_single_row_over_the_limit_keeps_short_fields(client, monkeypatch):
    """One row longer than TOOL_RESULT_CHARS (group_concat of several hundred names): the model
    gets that row with the long text cut and the counter n whole, not empty rows."""
    import ai_answer, finance_prompt
    sql = ("with r(i) as (select 1 union all select i+1 from r where i < 500) "
           "select group_concat('Expense item ' || i, ' | ') as all_names, count(*) as n from r")
    sent = _server(monkeypatch, calls_per_round=1, rounds=1, sql=sql)
    ai_answer.ask_local("what are my expenses?", finance_prompt.SYSTEM)
    shown = [m["content"] for m in sent[-1][1]["messages"] if m["role"] == "tool"]
    assert len(shown) == 1 and len(shown[0]) <= ai_answer.TOOL_RESULT_CHARS
    res = json.loads(shown[0])
    assert res["ok"] is True and res["truncated"] is True and res["cut_fields"] == ["all_names"]
    (row,) = res["rows"]
    assert row["n"] == 500 and row["all_names"].startswith("Expense item 1 | ")
    assert row["all_names"].endswith("...") and len(row["all_names"]) > 3000


def test_fallback_without_tools_has_no_schema_and_the_same_answer_limit(client, monkeypatch):
    """A server without tools (chat_with_tools -> None): chat() without `tools` and without the
    table map, with the same max_tokens as the tool path (before, the default 400 instead of 700)."""
    import ai_answer, db_tools, finance_prompt, llm_local
    sent = _server(monkeypatch)
    ai_answer.ask_local("how much do I have?", finance_prompt.SYSTEM)
    tool_path = sent[-1][1]
    assert "tools" in tool_path
    monkeypatch.setattr(llm_local, "chat_with_tools", lambda *a, **k: None)
    text, via_tools, sql_out = ai_answer.ask_local("how much do I have?", finance_prompt.SYSTEM)
    fallback = sent[-1][1]
    assert text == "Answer." and via_tools is False and sql_out == ""
    assert "tools" not in fallback
    schema = db_tools.schema_summary()
    assert schema and all(schema not in (m.get("content") or "") for m in fallback["messages"])
    assert all("wealth_items(" not in (m.get("content") or "") for m in fallback["messages"])
    assert fallback["max_tokens"] == tool_path["max_tokens"] == ai_answer.ANSWER_TOKENS
