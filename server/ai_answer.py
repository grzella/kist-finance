"""Local AI answer: the model call with the SQL tool, and the number check.

Split out of db_tools (which keeps only the safe, read-only database access) so the
app and the eval share one place. The warning about unsourced numbers is NOT part
of the answer text: it comes back in a separate `unsourced_numbers` field and the
UI shows it as a separate element, so it does not end up in `llm_log` or in the
stored recommendation opinion.
"""
import json
import os
import re

import db_tools

# Context budget of the tool path. llama-server runs with --ctx-size 16384 and --parallel 1,
# so a question has the whole slot context for the system prompt, the tool with the schema,
# RAG context, the question, query_db rounds and the answer. llama-server rejects a request
# longer than its context, and then all the tool work is lost and plain chat() answers without
# database data. LOCAL_LLM_CTX overrides the value when the slot has another context
# (--ctx-size divided by --parallel): smaller and the budget does not protect, larger and it wastes room.
try:
    CTX_TOKENS = int(os.environ.get("LOCAL_LLM_CTX") or 16384)
except ValueError:  # a typo in the environment must not break app startup
    CTX_TOKENS = 16384
ANSWER_TOKENS = 700   # the same answer limit on the tool path and the fallback
MAX_ROUNDS = 4
# One query_db result: as much as chat_with_tools cuts. Enforced here in whole rows, because
# that cut tore the JSON in half and took the `truncated` field off the end of the dict.
TOOL_RESULT_CHARS = 4000
# Qwen3 template: the fixed tool description and turn markers (_TEMPLATE_TOKENS, really about 100)
# and the wrapping of one result in <tool_response> and turn markers (_CALL_TOKENS, really 4 to 11).
_TEMPLATE_TOKENS = 200
_CALL_TOKENS = 15
# Rows stop this far before the budget: every call after it runs out adds the wrapping and a short
# refusal to the history (about 20 tokens), and the model sees the refusal only in the next round.
# Enough for about 30 refusals, i.e. 3 rounds of 10 calls, when the model ignores refusals.
_SPARE_TOKENS = 600
_TRUNC_NOTE = "result cut: narrow the SELECT (WHERE, aggregates, fewer columns)"
_BUDGET_ERROR = ("tool result limit for this question used up: "
                 "answer from the results so far")

# A run without spaces with at least one digit: number, date, time, UUID. Qwen3 splits digits one
# by one, and the letters and separators between them (3f2a, 2026-10-25T09:28) then go almost one
# per token. The lookbehind pins the match to a word start, so the regex stays linear.
_DIGIT_WORD = re.compile(r"(?<!\S)(?=\S*\d)\S+")


def _tokens(text):
    """Conservative Qwen3 token estimate without a tokenizer: a word with a digit is one token per
    character, the rest 2.3 characters per token. Calibrated with the real Qwen3 BPE on query_db
    results (also bare UUIDs and timestamps), the prompt, the schema and prose: the estimate does
    not go below the real count, and it overstates English prose about 1.6 times. Pinned in
    test_prompt_budget.py (test_token_estimate_is_not_below_qwen3)."""
    glued = sum(map(len, _DIGIT_WORD.findall(text)))
    return glued + (len(text) - glued) / 2.3


def _dump(res):
    # the same serialization as in chat_with_tools: the length here = the length the model sees
    return json.dumps(res, ensure_ascii=False, default=str)


def _fit(res, left):
    """(result, its JSON) fitting TOOL_RESULT_CHARS and `left` tokens: whole rows from the start
    plus truncated and a hint on how to narrow the query. (None, "") when even the result without
    rows does not fit."""
    text = _dump(res)
    if len(text) <= TOOL_RESULT_CHARS and _tokens(text) <= left:
        return res, text
    rows = res.get("rows") if isinstance(res, dict) else None
    if not isinstance(rows, list):
        return None, ""
    cut = dict(res, rows=[], truncated=True, note=_TRUNC_NOTE)
    text = _dump(cut)
    size, toks = len(text), _tokens(text)
    if size > TOOL_RESULT_CHARS or toks > left:
        return None, ""
    n = 0
    for row in rows:
        # json.dumps of a list joins the items with ", ", so the length grows incrementally
        part = _dump(row) + (", " if n else "")
        size, toks = size + len(part), toks + _tokens(part)
        if size > TOOL_RESULT_CHARS or toks > left:
            break
        n += 1
    # the first row alone is over the character limit; with the token budget used up the rows stay
    # empty, because scraps of an ordinary row tell the model nothing
    if n == 0 and rows and isinstance(rows[0], dict) and size > TOOL_RESULT_CHARS:
        return _shorten(cut, rows[0], left) or (cut, text)
    cut["rows"] = rows[:n]
    return cut, _dump(cut)


def _shorten(cut, row, left):
    """The first row alone is over the limit (group_concat, a JSON column): instead of empty rows,
    which the model reads as no data, that row with every text cut to an equal share of the room,
    with "..." and the names of the cut columns in cut_fields; short fields like n stay whole.
    (result, JSON) or None when even that does not fit."""
    names = [k for k, v in row.items() if isinstance(v, str)]
    if not names:
        return None
    keep = (TOOL_RESULT_CHARS - len(_dump(cut))) // len(names)
    while keep > 0:
        out = dict(cut, rows=[{k: v[:keep] + "..." if k in names and len(v) > keep else v
                               for k, v in row.items()}],
                   cut_fields=[k for k in names if len(row[k]) > keep])
        text = _dump(out)
        over = max(len(text) / TOOL_RESULT_CHARS, _tokens(text) / left)
        if over <= 1:
            return out, text
        # quotes and \n in JSON make the text longer than `keep`: shorten proportionally
        keep = min(keep - 1, int(keep / over))
    return None


def ask_local(ask, system, history=None, on_delta=None, on_status=None):
    """Local model with the read-only `query_db` tool; plain chat when the server has no tool
    support or the tool run yields nothing. Returns (text, via_tools, tool_results): via_tools is
    True only when the model actually called query_db at least once, not because it went the
    tool path; tool_results is exactly what the model saw. Shared by the app and the local eval,
    so the eval measures the answer the user sees.

    Order for llama-server's prompt cache: the system prompt and the tool (the Qwen3 template puts
    them in the system turn) do not depend on the question, and the schema changes only with the
    database schema and enum column values, so the next question recomputes only the RAG context
    and the question itself.

    history is the previous question and answer (follow-up), on_delta gets the content as it is
    generated and on_status a short status line. The UI clears what it showed after every status,
    because the model's sentence before a tool call is not part of the answer."""
    import llm_local
    say = on_status or (lambda text: None)
    try:
        sch = db_tools.schema_summary()
        if sch:
            tools = [{"type": "function", "function": {
                "name": "query_db",
                "description": "Run ONE read-only SQL SELECT against the user's "
                               "local finance database (SQLite) to check real "
                               "numbers before answering. Tables: " + sch,
                "parameters": {"type": "object", "required": ["sql"],
                               "properties": {"sql": {"type": "string", "description": "a single SELECT statement"}}}}}]
            seen = []
            # tokens for query_db results over the whole loop: everything else is known before the
            # first round, so the worst case stays inside the context (also with several calls per
            # round and a question close to MAX_PROMPT_CHARS). The model's turns (the sentence
            # before the calls, the SQL, the <tool_call> markers) go back into the history and the
            # handler does not see them; the server cuts each to max_tokens, so next to the answer
            # itself the reserve is ANSWER_TOKENS for each of the MAX_ROUNDS - 1 rounds whose
            # results the model still gets.
            left = (CTX_TOKENS - ANSWER_TOKENS * MAX_ROUNDS - _TEMPLATE_TOKENS
                    - _tokens((system or "") + _dump(tools) + ask
                              + "".join(m["content"] for m in history or [])))
            refused = False

            def query_db(sql=""):
                nonlocal left, refused
                say("checking the database")
                left -= _CALL_TOKENS
                res, text = _fit(db_tools.run_select(sql), left - _SPARE_TOKENS)
                if res is None:
                    # the full reason only once: later refusals stay in the history too, so keep them short
                    res = {"ok": False} if refused else {"ok": False, "error": _BUDGET_ERROR}
                    refused = True
                    text = _dump(res)
                left -= _tokens(text)
                seen.append(text)  # evidence for unsourced_numbers: the result after cutting
                return res
            lt = llm_local.chat_with_tools(ask, tools, {"query_db": query_db}, system=system,
                                           max_tokens=ANSWER_TOKENS, max_rounds=MAX_ROUNDS,
                                           history=history, on_delta=on_delta)
            if lt is not None:
                return lt, bool(seen), "\n".join(seen)
    except Exception:
        pass
    # without the tool also without the schema (a table map without query_db only eats context);
    # the same answer limit as on the tool path, since it is the same answer to the same question
    say("answering without the database")
    return llm_local.chat(ask, system=system, max_tokens=ANSWER_TOKENS, think=False,
                          history=history, on_delta=on_delta), False, ""


# thousands separators: space, no-break space and narrow no-break space (U+202F, which is how
# e.g. Intl.NumberFormat formats numbers for pl-PL)
_NUM = re.compile(r"\d+(?:[ \u00a0\u202f.,]\d+)*")
_SEP = re.compile(r"[ \u00a0\u202f.,]")
# A longer run of digits is a model repetition loop or an identifier, not an amount;
# float() would give inf, and round(inf) an exception that would kill the whole answer (500).
_MAX_DIGITS = 18


def _parse_number(tok, percent=False):
    """The value of a token in PL ("1 280,00", "1.280,00") or EN ("1,280.00", "1280.5") notation.
    The last separator with 1 to 2 digits after it is the fraction, groups of 3 digits are
    thousands; `percent` (the token stands right before "%") means the last separator is always
    decimal ("5,850%"). An ambiguous notation (the date "24.10.2026") or one longer than
    _MAX_DIGITS gives None."""
    groups = _SEP.split(tok)
    if sum(map(len, groups)) > _MAX_DIGITS:
        return None
    if len(groups) == 1:
        return float(groups[0])
    tail = groups[-1]
    if len(tail) <= 2 or (percent and tok[-len(tail) - 1] in ".,"):
        return float("".join(groups[:-1]) + "." + tail)
    # a leading zero is never a thousands group: "0,125" is a fraction, not 125
    if len(groups) == 2 and groups[0] == "0" and tok[1] in ".,":
        return float("0." + tail)
    if len(groups[0]) <= 3 and all(len(g) == 3 for g in groups[1:]):
        return float("".join(groups))
    if len(groups) == 2 and tok[len(groups[0])] in ".,":
        return float(groups[0] + "." + tail)   # one separator, long fraction: "3.14159"
    return None


def unsourced_numbers(answer, evidence):
    """Numbers in the answer that appear nowhere in the evidence (context, question, SQL results):
    computed, rounded or invented. Parsed values are compared, so "1 280,00" matches "1280.0" in
    either locale, and "12" no longer covers "12 000"; a match counts after rounding to whole
    units or to 2 places. Only numbers with 3+ digits or a fraction count; a year present in the
    evidence is never flagged."""
    have_units, have_cents, have_raw = set(), set(), set()
    for m in _NUM.finditer(evidence or ""):
        t = m.group()
        have_raw.add(re.sub(r"\D", "", t))
        v = _parse_number(t, m.string.startswith("%", m.end()))
        if v is not None:
            have_units.add(round(v))
            have_cents.add(round(v, 2))
        else:
            # ambiguous notation (a date, a long identifier): every digit run counts on its own,
            # so "24.10.2026" still covers the year 2026; int, because unlike float it has no upper bound
            have_units.update(int(p) for p in re.findall(r"\d+", t))
    out = []
    for m in _NUM.finditer(answer or ""):
        tok = m.group()
        digits = re.sub(r"\D", "", tok)
        if len(digits) < 3 and not re.search(r"[.,]\d", tok):
            continue
        v = _parse_number(tok, m.string.startswith("%", m.end()))
        if v is None:
            # a date in another notation than in the evidence ("24.10.2026" vs "2026-10-24")
            # passes when each of its digit runs is covered on its own
            covered = digits in have_raw or all(
                int(p) in have_units for p in re.findall(r"\d+", tok))
        else:
            covered = round(v) in have_units or round(v, 2) in have_cents
        if not covered and tok not in out:
            out.append(tok)
    return out
