"""SQL tool path and unsourced numbers (local LLM audit).

Three things the guard in test_security.py did not check:
  1. the SQLite authorizer in db_tools.run_select: an allowlist of domain tables
     (internal app tables, PRAGMA, ATTACH rejected), while REPLACE() and string
     literals no longer trip the regex;
  2. schema_summary without internal tables, with enum column values;
  3. unsourced_numbers compares values, not digit strings (orders of magnitude),
     and ask_local reports via_tools only after a real query_db call.

Tests run on the throwaway DB from conftest (data_dir); the local llama-server is
always a stub (monkeypatch llm_local.chat_with_tools).
"""
import re
import sqlite3

import pytest


@pytest.fixture()
def dbt(data_dir):
    import config
    config.setup()
    import engine_bridge  # noqa: F401 (puts the engine on sys.path, module `db`)
    import db_tools
    import experience
    import llm_log
    import planner_business
    import rag
    # internal tables are created lazily on the module's first use; the test needs them
    rag.ensure_tables()
    llm_log.ensure_tables()
    experience.ensure_tables()
    planner_business.ensure_actions_table()
    return db_tools


# ---------------------------------------------------------------- A. via_tools

def test_via_tools_false_when_model_answers_without_a_tool_call(dbt, monkeypatch):
    """The model went the tool path but did not call query_db: via_tools=False."""
    import ai_answer
    import llm_local
    monkeypatch.setattr(llm_local, "chat_with_tools", lambda *a, **k: "answer without SQL")
    text, via_tools, sql_out = ai_answer.ask_local("how much do I have?", "system")
    assert text == "answer without SQL" and via_tools is False and sql_out == ""


def test_via_tools_true_only_after_a_real_query_db_call(dbt, monkeypatch):
    import ai_answer
    import llm_local

    def fake_tools(prompt, tools, handlers, system=None, **k):
        handlers["query_db"](sql="select 1 as x")
        return "you have 1"

    monkeypatch.setattr(llm_local, "chat_with_tools", fake_tools)
    text, via_tools, sql_out = ai_answer.ask_local("how much do I have?", "system")
    assert text == "you have 1" and via_tools is True and '"x": 1' in sql_out


# ---------------------------------------------------------------- B. unsourced_numbers

# the dbt fixture here too: ai_answer imports db_tools, and that imports the engine's `db`
# module, which reaches sys.path only through engine_bridge (the test must run alone and with -k)

def test_unsourced_numbers_respects_orders_of_magnitude(dbt):
    """"12" in the evidence does not cover "12 000" or "120 000" (the old key of digits
    without zeros gave "12" for all of them)."""
    import ai_answer
    got = ai_answer.unsourced_numbers("you have 12 000 and 120 000, that is 12 goals",
                                      "12 goals on the list")
    assert got == ["12 000", "120 000"]


def test_unsourced_numbers_matches_pl_and_en_formats(dbt):
    import ai_answer
    assert ai_answer.unsourced_numbers("1280 and 1 280", "balance 1 280,00") == []
    assert ai_answer.unsourced_numbers("1280", "balance 1,280.00") == []
    assert ai_answer.unsourced_numbers("1 280,00", "1280.0") == []
    assert ai_answer.unsourced_numbers("1.280,00", "balance 1280") == []
    # narrow no-break space (U+202F) as the thousands separator
    assert ai_answer.unsourced_numbers("1" + chr(0x202F) + "280 EUR", "balance 1280") == []


def test_unsourced_numbers_year_present_in_material_is_not_flagged(dbt):
    import ai_answer
    assert ai_answer.unsourced_numbers("in 2026", "plan for 2026") == []
    assert ai_answer.unsourced_numbers("in 2026", "as of 24.10.2026") == []
    assert ai_answer.unsourced_numbers("in 2027", "plan for 2026") == ["2027"]
    # the same date in another notation is not an unsourced number, another date is
    assert ai_answer.unsourced_numbers("as of 24.10.2026", "as_of 2026-10-24") == []
    assert ai_answer.unsourced_numbers("as of 25.10.2026", "as_of 2026-10-24") == ["25.10.2026"]


def test_unsourced_numbers_keeps_old_contract(dbt):
    """The old test: only tokens with 3+ digits or a fraction, as written, without duplicates."""
    import ai_answer
    got = ai_answer.unsourced_numbers("1 280,00 and 5,6% over 3 goals, about 1,3 m in 2026, again 1,3",
                                      "balance 1280.0; rate 5.60; year 2026")
    assert got == ["1,3"]


def test_unsourced_numbers_survives_long_digit_runs(dbt):
    """A model repetition loop (hundreds of digits) must not kill the answer: float('9'*400) is inf,
    and round(inf) raised OverflowError, so _ai_answer ended in a 500."""
    import ai_answer
    run = "9" * 400
    assert ai_answer.unsourced_numbers("you have 12 000 EUR " + run, "12 000") == [run]
    assert ai_answer.unsourced_numbers("you have 12 000", "id " + run) == ["12 000"]
    assert ai_answer.unsourced_numbers(run, run) == []


def test_unsourced_numbers_rates_and_leading_zero(dbt):
    """"0,125" is a fraction, not 125; the rate "5,850%" is 5.85, so "5,85%" is covered
    and "5 850" is not; a 0.255 share from SQL does not cover a made-up 255."""
    import ai_answer
    assert ai_answer.unsourced_numbers("rate 5,85%", "WIBOR 5,850%") == []
    assert ai_answer.unsourced_numbers("you have 5 850", "WIBOR 5,850%") == ["5 850"]
    assert ai_answer.unsourced_numbers("made up 255", '{"ratio": 0.255}') == ["255"]


def test_parse_number_heuristics(dbt):
    import ai_answer
    p = ai_answer._parse_number
    assert p("1 280,00") == 1280.0 and p("1.280,00") == 1280.0 and p("1,280.00") == 1280.0
    assert p("1280.5") == 1280.5 and p("1,3") == 1.3 and p("12 000") == 12000.0
    assert p("1 200 000") == 1200000.0 and p("3.14159") == 3.14159
    assert p("24.10.2026") is None
    assert p("0,125") == 0.125 and p("0.0585") == 0.0585 and p("5,850") == 5850.0
    assert p("5,850", percent=True) == 5.85 and p("1 280", percent=True) == 1280.0
    assert p("9" * 19) is None


# ---------------------------------------------------------------- C/D. authorizer + _FORBID

@pytest.mark.parametrize("sql", [
    "select * from rag_chunks",
    "select count(*) from llm_log",
    "select key, value from app_settings",
    "select lesson from agent_experiences",
    "select (select count(*) from llm_log) as n",
    "select name from sqlite_master",
])
def test_internal_tables_are_refused_by_the_authorizer(dbt, sql):
    r = dbt.run_select(sql)
    assert r["ok"] is False and "internal" in r["error"], r


def test_domain_table_passes(dbt):
    import planner_wealth
    # own row: other tests (test_batch_b_recs) clear the seeded wealth items
    iid = planner_wealth.add_wealth_item({"name": "dbt-probe", "kind": "cushion", "value": 1})
    try:
        r = dbt.run_select("select name, kind from wealth_items where name = 'dbt-probe'")
        assert r["ok"] and r["rows"] == [{"name": "dbt-probe", "kind": "cushion"}]
    finally:
        planner_wealth.delete_wealth_item(iid)
    r = dbt.run_select("select count(*) as n from goals")
    assert r["ok"] and list(r["rows"][0]) == ["n"]


def test_replace_function_and_string_literals_are_not_false_positives(dbt):
    r = dbt.run_select("select replace('a','a','b') as r")
    assert r["ok"] and r["rows"] == [{"r": "b"}]
    r = dbt.run_select("select 'delete' as x")
    assert r["ok"] and r["rows"] == [{"x": "delete"}]
    r = dbt.run_select("select 'it''s a drop table' as x")
    assert r["ok"] and r["rows"] == [{"x": "it's a drop table"}]


def test_write_words_outside_literals_still_refused(dbt):
    for sql in ("select 'x' as a, (delete from goals) as b",
                "with x as (select 1) insert into goals select * from x",
                "select 1 drop table goals"):
        assert dbt.run_select(sql)["ok"] is False, sql


def test_attach_and_pragma_refused_by_both_layers(dbt):
    for sql in ("attach database ':memory:' as m", "pragma table_info(goals)",
                "select name from pragma_table_info('goals')"):
        assert dbt.run_select(sql)["ok"] is False, sql
    # the authorizer alone (without the regex) rejects too: proof it is the first layer
    con = dbt._connect()
    try:
        known, allowed = dbt._schema_names(con)
        con.set_authorizer(dbt._authorizer(allowed, known, []))
        for sql in ("attach database ':memory:' as m", "pragma table_info(goals)",
                    "select load_extension('x')", "select * from rag_chunks"):
            with pytest.raises(sqlite3.Error):
                con.execute(sql)
        assert con.execute("select count(*) from goals").fetchone()[0] >= 0
    finally:
        con.close()


def test_recursive_cte_and_table_functions_still_work(dbt):
    """CTE aliases are not in the schema, so the authorizer does not block them (the timing
    test in test_security relies on a recursive CTE)."""
    r = dbt.run_select("with r(n) as (select 1 union all select n+1 from r where n < 5) "
                       "select count(*) as c from r a, r b")
    assert r["ok"] and r["rows"] == [{"c": 25}]
    r = dbt.run_select("select value from json_each('[1,2]')")
    assert r["ok"] and [x["value"] for x in r["rows"]] == [1, 2]


# ---------------------------------------------------------------- E. schema_summary

def test_schema_summary_hides_internal_tables_and_shows_enum_values(dbt):
    import planner_business, planner_expenses, planner_wealth
    # an enum column without rows = no braces (the seed adds no actions)
    if dbt.run_select("select count(*) as n from actions")["rows"][0]["n"] == 0:
        assert re.search(r"actions\([^)]*\bstatus,", dbt.schema_summary())
    # own rows: other tests clear the seeded items, so the values are planted here
    wid = planner_wealth.add_wealth_item({"name": "dbt-enum", "kind": "cushion", "value": 1})
    eid = planner_expenses.add_expense_item({"name": "dbt-enum", "payer": "me"})
    aid = planner_business.add_action({"title": "dbt-enum"})
    try:
        s = dbt.schema_summary()
    finally:
        planner_wealth.delete_wealth_item(wid)
        planner_expenses.delete_expense_item(eid)
        planner_business.delete_action(aid)
    assert s
    for t in dbt.INTERNAL_TABLES:
        assert f"{t}(" not in s, t
    assert "goals(" in s and "wealth_items(" in s
    m = re.search(r"wealth_items\([^)]*\bkind\{([^}]*)\}", s)
    assert m and "cushion" in m.group(1).split(", "), s
    m = re.search(r"expense_items\([^)]*\bpayer\{([^}]*)\}", s)
    assert m and "me" in m.group(1).split(", "), s
    m = re.search(r"actions\([^)]*\bstatus\{([^}]*)\}", s)
    assert m and "backlog" in m.group(1).split(", "), s


def test_schema_summary_marks_a_cut_enum_list(dbt):
    """Over _ENUM_LIMIT distinct values: only the first ones and a "..." marker, otherwise
    the model would take the list as complete and filter WHERE by it alone."""
    import planner_expenses
    ids = [planner_expenses.add_expense_item({"name": f"dbt-cut-{i}", "payer": f"dbt-payer-{i:02d}"})
           for i in range(dbt._ENUM_LIMIT + 1)]
    try:
        s = dbt.schema_summary()
    finally:
        for i in ids:
            planner_expenses.delete_expense_item(i)
    m = re.search(r"expense_items\([^)]*\bpayer\{([^}]*)\}", s)
    assert m, s
    vals = m.group(1).split(", ")
    assert vals[-1] == "..." and len(vals) == dbt._ENUM_LIMIT + 1, vals


def test_semicolon_inside_literal_is_not_a_second_statement(dbt):
    import db_tools
    assert db_tools.run_select("select group_concat(name, '; ') as names from goals")["ok"] is True
    assert db_tools.run_select("select 1; select 2")["ok"] is False
