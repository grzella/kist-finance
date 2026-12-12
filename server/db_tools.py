"""Read-only SQL access for the local AI (tool calling).

Lets the local model CHECK real numbers in the user's database instead of
guessing from RAG excerpts. Defense in depth: the connection is opened
read-only at the SQLite level (file:...?mode=ro), a SQLite authorizer lets
through only reads of allowlisted domain tables (no PRAGMA/ATTACH/writes, no
internal app tables), on top of that only a single SELECT/WITH statement
passes validation, and results are capped at MAX_ROWS.
Every tool round-trip ends up in the prompt log like any other AI call.
"""
import re
import sqlite3
import time

import db as _db

MAX_ROWS = 40
# Wall-clock budget for ONE SELECT. `sqlite3(timeout=...)` is only a busy-timeout
# on LOCKS — it does NOT bound query compute time. Without this, the model (e.g.
# steered by content injected via RAG/market text) could emit an unbounded
# cartesian product / aggregate and freeze the single Flask worker.
QUERY_SECONDS = 3.0
# progress handler fires every N SQLite VM instructions; non-zero return aborts
_PROGRESS_OPS = 10000

# Internal app tables: RAG memory, prompt log, settings, lessons, audit. The model
# does not need them to compute finances, and reading them it would quote itself
# (briefs, lessons) or pull keys and paths out of settings. They are neither in the
# schema map nor in the authorizer's allowlist.
INTERNAL_TABLES = frozenset({
    "rag_chunks", "llm_log", "app_settings", "agent_experiences", "app_audit"})

# Enum-like columns: the model writes their values into WHERE, so it has to see
# the real labels ('cushion', 'w trakcie') instead of guessing translations.
_ENUM_COLS = {"wealth_items": ("kind",), "expense_items": ("payer",), "actions": ("status",)}
_ENUM_LIMIT = 12

# Second layer (the first is the SQLite authorizer in run_select): write/DDL keywords
# outside string literals. REPLACE deliberately absent: it is also a plain SQL string
# function, and the authorizer rejects a REPLACE INTO statement anyway.
_FORBID = re.compile(
    r"(?i)(^|[^a-z0-9_])(insert|update|delete|drop|alter|create|attach|detach"
    r"|pragma|vacuum|reindex|begin|commit)($|[^a-z0-9_])")
# a single-quoted literal, with a doubled '' as the escape
_LITERAL = re.compile(r"'(?:[^']|'')*'")


def _connect():
    path = _db.get_db_path()
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3)
    con.row_factory = sqlite3.Row
    return con


def _quote(ident):
    return '"' + str(ident).replace('"', '""') + '"'


def _schema_names(con):
    """All schema objects (tables and views) and the subset the model may read."""
    rows = con.execute("select name, type from sqlite_master "
                       "where type in ('table', 'view') order by name").fetchall()
    known = {r[0] for r in rows}
    allowed = [r[0] for r in rows if r[1] == "table"
               and not r[0].startswith("sqlite_") and r[0] not in INTERNAL_TABLES]
    return known, allowed


def _authorizer(allowed, known, denied):
    """Callback for con.set_authorizer(): allows only SELECT, CTE recursion, SQL
    functions (except load_extension) and reads of allowlisted tables. A name outside
    the schema in SQLITE_READ is a CTE/subquery alias (SQLite already resolved it) or a
    table-valued function like json_each, so it passes; `denied` collects rejected
    tables so the model gets a readable error instead of a bare 'not authorized'."""
    allowed = set(allowed)

    def auth(action, arg1, arg2, _dbname, _source):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if arg1 in allowed:
                return sqlite3.SQLITE_OK
            # SQLite reports a table-valued function name as written (PRAGMA_TABLE_INFO)
            if arg1 in known or str(arg1 or "").lower().startswith(("sqlite_", "pragma_")):
                denied.append(arg1)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            return (sqlite3.SQLITE_DENY if str(arg2 or "").lower() == "load_extension"
                    else sqlite3.SQLITE_OK)
        return sqlite3.SQLITE_DENY
    return auth


def schema_summary(max_cols=14):
    """Compact 'table(col, col…)' map handed to the model in the tool description: only
    allowlisted tables, enum-like columns with their values, e.g. kind{cash, stock}."""
    try:
        con = _connect()
        _known, allowed = _schema_names(con)
        parts = []
        for t in allowed:
            cols = [r[1] for r in con.execute(f"pragma table_info({_quote(t)})")][:max_cols]
            shown = []
            for c in cols:
                if c in _ENUM_COLS.get(t, ()):
                    # one row over the limit: the model must see that the list is cut,
                    # otherwise it puts only the shown values into WHERE
                    rows = con.execute(
                        "select distinct " + _quote(c) + " from " + _quote(t)
                        + " where " + _quote(c) + " is not null order by 1 limit "
                        + str(_ENUM_LIMIT + 1)).fetchall()
                    vals = [str(r[0]) for r in rows[:_ENUM_LIMIT]]
                    if len(rows) > _ENUM_LIMIT:
                        vals.append("...")
                    if vals:
                        c = c + "{" + ", ".join(vals) + "}"
                shown.append(c)
            parts.append(f"{t}({', '.join(shown)})")
        con.close()
        return "; ".join(parts)
    except Exception:
        return ""


def run_select(sql=""):
    """Execute ONE SELECT and return rows as dicts; any violation → error dict."""
    q = (sql or "").strip().rstrip(";").strip()
    if not re.match(r"(?i)^(select|with)\b", q):
        return {"ok": False, "error": "only a single SELECT (or WITH…SELECT) is allowed"}
    # a semicolon in a literal ("group_concat(name, '; ')") is data, not a second statement
    if ";" in _LITERAL.sub("''", q):
        return {"ok": False, "error": "multiple statements are not allowed"}
    if _FORBID.search(_LITERAL.sub("''", q)):
        return {"ok": False, "error": "write/DDL keywords are not allowed"}
    denied = []
    try:
        con = _connect()
        known, allowed = _schema_names(con)
        con.set_authorizer(_authorizer(allowed, known, denied))
        deadline = time.monotonic() + QUERY_SECONDS
        # abort the query once it exceeds the time budget (guards against a DoS
        # via a heavy JOIN/aggregate, which fetchmany() does not bound)
        con.set_progress_handler(
            lambda: 1 if time.monotonic() > deadline else 0, _PROGRESS_OPS)
        try:
            rows = [dict(r) for r in con.execute(q).fetchmany(MAX_ROWS)]
        finally:
            con.set_progress_handler(None, 0)
            con.set_authorizer(None)
            con.close()
        return {"ok": True, "rows": rows, "truncated": len(rows) == MAX_ROWS}
    except Exception as e:
        if denied:
            return {"ok": False, "error": f"table {denied[0]} is internal and not available "
                                          "to the tool (use the tables from the description)"}
        return {"ok": False, "error": str(e)[:200]}
