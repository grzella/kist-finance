"""RAG after the local LLM audit: atomic index swap, source hygiene (no self-quoting of model
briefs), lessons rated down kept out of the prompt, the in-memory index (BM25 statistics and
decoded vectors; robust to a clear from another thread and to a broken embedding), fixed
expenses in the index, batched reindex embeddings (embed_many). No embedding server: vectors
come from a deterministic llm_local.embed stand-in or a fake HTTP layer (urlopen)."""
import hashlib
import io
import json
import math
import threading
import uuid
from contextlib import contextmanager
from datetime import date, timedelta

import pytest

import engine_bridge as eb


def _fake_embed(text):
    """Fixed vector from the text's sha256: same text, same vector; different texts, different ones."""
    digest = hashlib.sha256((text or "").encode("utf-8")).digest()
    return [b / 255.0 + 0.01 for b in digest[:8]]


def _fake_embed_many(texts, batch=16, **kw):
    """embed_many consistent with _fake_embed: the same batch path as a server that supports it."""
    return [_fake_embed(t) if t else None for t in texts]


def _count():
    return eb._rows("select count(*) c from rag_chunks")[0]["c"]


def _count_from_other_thread():
    """count(*) from a separate connection in a separate thread: what a concurrent
    /api/llm/ask request sees while a reindex runs."""
    seen = []
    t = threading.Thread(target=lambda: seen.append(_count()))
    t.start()
    t.join()
    return seen[0]


def test_reindex_keeps_old_index_visible_until_swap(client, monkeypatch):
    """While embeddings are computed (minutes on real data) and even after the `delete` inside
    the swap transaction, search() must see the whole old index: the swap is one transaction at
    the end, not a delete up front and row-by-row autocommit."""
    import llm_local
    import rag
    # index without vectors: nothing to reuse, so the second reindex embeds every chunk. Vectors left
    # in the DB by earlier test modules would carry over even without a server (reindex reuses
    # embeddings of unchanged chunks), so drop them first.
    rag.ensure_tables()
    with eb._transaction() as con:
        con.execute("update rag_chunks set embedding = null")
    monkeypatch.setattr(llm_local, "embed", lambda text: None)
    monkeypatch.setattr(llm_local, "embed_many", lambda texts, **kw: [None] * len(texts))
    before = rag.reindex()["chunks"]
    assert before > 0 and _count() == before

    seen, batched = [], []

    def embed_and_peek(text):
        seen.append(_count())           # what a concurrent reader sees right now
        return _fake_embed(text)

    def embed_many_and_peek(texts, **kw):
        seen.append(_count())
        batched.extend(texts)
        return _fake_embed_many(texts)

    monkeypatch.setattr(llm_local, "embed", embed_and_peek)
    monkeypatch.setattr(llm_local, "embed_many", embed_many_and_peek)

    # a second reader looks at the table right after `delete`, before commit: a regression like
    # "delete and insert in separate _exec" or a commit per statement would show 0 rows here
    mid_swap = []
    real_transaction = eb._transaction

    @contextmanager
    def peeking_transaction():
        with real_transaction() as con:
            class Peek:
                def execute(self, sql, *args):
                    cur = con.execute(sql, *args)
                    if sql.lstrip().lower().startswith("delete"):
                        mid_swap.append(_count_from_other_thread())
                    return cur

                def executemany(self, *args):
                    return con.executemany(*args)
            yield Peek()

    monkeypatch.setattr(eb, "_transaction", peeking_transaction)
    r = rag.reindex()
    assert len(batched) == before + 1   # batch probe + every chunk, all through embed_many
    assert len(seen) == 3               # embed() probe, embed_many() probe, one batch of chunks
    assert all(c == before for c in seen), f"old index vanished mid-run: {sorted(set(seen))}"
    assert mid_swap == [before], f"after delete, before commit the reader saw: {mid_swap}"
    assert r["embedded"] == r["chunks"] == _count() == before


def test_gather_skips_llm_written_analyses_keeps_others(client):
    """Market briefs and the AI-learning summary are written by the model: they do not come
    back to it through RAG. Other saved analyses stay."""
    import planner
    import rag
    keys = {"analysis_market_brief_x": "market brief written by the local model",
            "analysis_ai_learning": json.dumps({"assessment": "summary written by the model"}),
            "analysis_other": "manual analysis of interest rates and the loan margin"}
    planner.set_settings(keys)
    try:
        analyses = {ref for src, ref, *_ in rag._gather() if src == "analysis"}
        assert "analysis_other" in analyses
        assert "analysis_market_brief_x" not in analyses and "analysis_ai_learning" not in analyses
        rag.reindex()
        refs = {r["ref"] for r in eb._rows("select ref from rag_chunks where source = 'analysis'")}
        assert "analysis_other" in refs
        assert not any(r.startswith("analysis_market_brief") or r == "analysis_ai_learning" for r in refs)
    finally:
        eb._exec("delete from app_settings where key in (?,?,?)", tuple(keys))


def test_context_drops_lesson_rated_down_more_than_up(client):
    """A lesson with down > up (the `bad` rule from experience.listing) stays out of the context;
    a lesson with up >= down gets in. Missing stats do not block the answer."""
    import experience
    import llm_log
    import rag
    # both texts share a rare token, so both lessons are surely candidates (pure BM25)
    bad_id = experience.save("how big is my buffer testbuffer77",
                             "Count testbuffer77 in months of fixed expenses, not in currency.")
    good_id = experience.save("cash buffer testbuffer77",
                              "Compare testbuffer77 with the sum of fixed expenses.")
    log_ids = []
    try:
        rag.reindex()
        for ref, rating in ((bad_id, -1), (bad_id, -1), (bad_id, 1), (good_id, 1), (good_id, -1)):
            lid = llm_log.record("q", {"mode": "local", "local": {"ok": True, "text": "a"},
                                       "sources": [{"source": "experience", "ref": ref}]})
            llm_log.rate(lid, rating)
            log_ids.append(lid)
        assert llm_log.lesson_stats()[bad_id]["down"] > llm_log.lesson_stats()[bad_id]["up"]

        _, used = rag.context_with_sources("how many months of testbuffer77 do I have in expenses")
        lessons = [u["ref"] for u in used if u["source"] == "experience"]
        assert lessons == [good_id], lessons

        # ratings flip: the lesson is back in play (one lesson per answer, the top-ranked one)
        for lid in log_ids[:2]:
            llm_log.rate(lid, 1)
        _, used = rag.context_with_sources("how many months of testbuffer77 do I have in expenses")
        lessons = [u["ref"] for u in used if u["source"] == "experience"]
        assert len(lessons) == 1 and lessons[0] in (bad_id, good_id)
    finally:
        for eid in (bad_id, good_id):
            experience.delete(eid)
        for lid in log_ids:
            eb._exec("delete from llm_log where id = ?", (lid,))
        rag.reindex()


class _CountingJson:
    """json as seen by rag.py only: counts loads, passes dumps through."""

    def __init__(self):
        self.loads_calls = 0

    def loads(self, s, *a, **k):
        self.loads_calls += 1
        return json.loads(s, *a, **k)

    def dumps(self, *a, **k):
        return json.dumps(*a, **k)


_Q = "goal debt wealth retirement"


def test_search_serves_vectors_from_cache_until_reindex(client, monkeypatch):
    """The second question decodes no embeddings (same ranking with and without the cache),
    and reindex invalidates the cache."""
    import llm_local
    import rag
    monkeypatch.setattr(llm_local, "embed", _fake_embed)
    monkeypatch.setattr(llm_local, "embed_many", _fake_embed_many)
    rag.reindex()
    assert rag.status()["embedded"] > 0

    counting = _CountingJson()
    monkeypatch.setattr(rag, "json", counting)
    rag._index_clear()
    first = rag.search(_Q, k=5)
    decoded = counting.loads_calls
    assert first and decoded == rag.status()["embedded"]      # cold cache: each vector once
    assert len(rag._INDEX.vecs) == decoded

    second = rag.search(_Q, k=5)
    assert second == first
    assert counting.loads_calls == decoded                     # warm cache: no decoding

    rag.reindex()
    assert rag._INDEX is None                                  # new index = empty cache
    third = rag.search(_Q, k=5)
    assert counting.loads_calls == 2 * decoded                 # rebuilt once, not per question
    assert [h["text"] for h in third] == [h["text"] for h in first]


def test_search_survives_reindex_from_other_thread_mid_question(client, monkeypatch):
    """A reindex from the scheduler thread finishes in the middle of someone else's search():
    BM25 already computed on the old index, vectors still to be read. The reader works on one
    reference snapshot, so it gets the same result as without the reindex, not a KeyError or a
    ranking stitched from old and new (a 500 or wrong context on /api/llm/ask)."""
    import llm_local
    import rag
    monkeypatch.setattr(llm_local, "embed", _fake_embed)
    monkeypatch.setattr(llm_local, "embed_many", _fake_embed_many)
    rag.reindex()
    expected = rag.search(_Q, k=5)   # warm index, as on the next question
    warm = rag._INDEX
    assert expected and warm is not None

    fired = []

    def embed_with_reindex(text):
        if text == _Q and not fired:
            fired.append(1)
            t = threading.Thread(target=rag.reindex)   # new ids, index cleared
            t.start()
            t.join()
        return _fake_embed(text)

    monkeypatch.setattr(llm_local, "embed", embed_with_reindex)
    assert rag.search(_Q, k=5) == expected
    assert fired and rag._INDEX is None   # the clear happened, just not on the reader's snapshot
    assert rag.search(_Q, k=5) == expected and rag._INDEX is not warm


def test_cache_keeps_working_with_undecodable_embedding(client, monkeypatch):
    """A row whose embedding is not a list of numbers does not disable the cache for good: it gets
    a None entry (lexical only), and the second question decodes nothing."""
    import llm_local
    import rag
    monkeypatch.setattr(llm_local, "embed", _fake_embed)
    monkeypatch.setattr(llm_local, "embed_many", _fake_embed_many)
    rag.reindex()
    bad = {uuid.uuid4().hex: "not-json", uuid.uuid4().hex: '[0.5, "x"]'}   # a list, but not of numbers
    for bid, emb in bad.items():
        eb._exec("insert into rag_chunks (id, source, ref, text, created_at, embedding) values (?,?,?,?,?,?)",
                 (bid, "x-broken", "", "goal debt with a broken vector " + bid, "2026-01-01", emb))

    counting = _CountingJson()
    monkeypatch.setattr(rag, "json", counting)
    try:
        rag._index_clear()
        first = rag.search("goal debt wealth", k=5)
        decoded = counting.loads_calls
        assert first and decoded == rag.status()["embedded"]
        assert all(rag._INDEX.vecs[bid] is None for bid in bad)
        second = rag.search("goal debt wealth", k=5)
        assert second == first
        assert counting.loads_calls == decoded, "a broken row forces decoding on every question"
    finally:
        eb._exec("delete from rag_chunks where source = 'x-broken'")
        rag._index_clear()


def test_search_reloads_cache_when_rows_change_outside_reindex(client, monkeypatch):
    """A row inserted outside reindex (new id) reaches semantics too: the cache does not hide
    fresh data, and rows without an embedding stay out of the vector cache."""
    import llm_local
    import rag
    monkeypatch.setattr(llm_local, "embed", _fake_embed)
    monkeypatch.setattr(llm_local, "embed_many", _fake_embed_many)
    rag.reindex()
    rag.search("goal", k=3)
    assert "x-novector" not in {r["source"] for r in eb._rows("select source from rag_chunks")}
    eb._exec("insert into rag_chunks (id, source, ref, text, created_at, embedding) values (?,?,?,?,?,?)",
             (uuid.uuid4().hex, "x-novector", "", "chunk without a vector", "2026-01-01", None))
    new_id = uuid.uuid4().hex
    eb._exec("insert into rag_chunks (id, source, ref, text, created_at, embedding) values (?,?,?,?,?,?)",
             (new_id, "x-vector", "", "chunk with a vector", "2026-01-01",
              json.dumps(rag._normalize(_fake_embed("chunk with a vector")))))
    try:
        rag.search("chunk", k=3)
        vecs = rag._INDEX.vecs
        assert new_id in vecs
        assert all(r["embedding"] is not None for r in eb._rows(
            "select embedding from rag_chunks where id in (%s)" % ",".join("?" * len(vecs)), tuple(vecs)))
    finally:
        eb._exec("delete from rag_chunks where source like 'x-%'")
        rag._index_clear()


def _bm25_from_scratch(query, rows):
    """BM25 before the in-memory index (tokenization and df from scratch on every question):
    the reference the index must match bit for bit."""
    import rag
    q = set(rag._tok(query))
    if not q:
        return {}
    docs = [rag._tok(r["text"]) for r in rows]
    N = len(docs)
    avgdl = sum(len(d) for d in docs) / N or 1
    df = {}
    for toks in docs:
        for t in set(toks):
            df[t] = df.get(t, 0) + 1
    k1, b = 1.5, 0.75
    out = {}
    for i, toks in enumerate(docs):
        if not toks:
            continue
        tf = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        dl = len(toks)
        s = 0.0
        for t in q:
            if t not in tf:
                continue
            idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
            s += idf * (tf[t] * (k1 + 1)) / (tf[t] + k1 * (1 - b + b * dl / avgdl))
        if s > 0:
            out[i] = s
    return out


_QUERIES = (_Q, "what is the loan installment after the fixed rate period",
            "fixed expenses subscriptions", "job offer total per month", "zzz-no-hits", "the a of")


def _search_rows():
    return eb._rows("select id, source, ref, text, created_at, "
                    "embedding is not null as has_emb from rag_chunks")


def test_bm25_index_scores_identical_to_scratch(client, monkeypatch):
    """BM25 from the in-memory index gives exactly the same scores (==, not approximately) as
    computed from scratch, also after a rebuild from the previous index when a row was added
    outside reindex. A question asked with a warm and a cold index returns the same ranking."""
    import llm_local
    import rag
    monkeypatch.setattr(llm_local, "embed", lambda text: None)
    monkeypatch.setattr(llm_local, "embed_many", lambda texts, **kw: [None] * len(texts))
    rag.reindex()
    rows = _search_rows()
    for q in _QUERIES:
        assert rag._bm25_scores(q, rag._index(rows)) == _bm25_from_scratch(q, rows), q
    assert any(_bm25_from_scratch(q, rows) for q in _QUERIES)   # the test must not pass on empties only

    warm = [rag.search(q, k=8) for q in _QUERIES]
    rag._index_clear()
    assert [rag.search(q, k=8) for q in _QUERIES] == warm

    eb._exec("insert into rag_chunks (id, source, ref, text, created_at, embedding) values (?,?,?,?,?,?)",
             (uuid.uuid4().hex, "x-new", "", "a new goal and a new debt added outside the reindex",
              "2026-01-01", None))
    try:
        rows = _search_rows()
        for q in _QUERIES:
            assert rag._bm25_scores(q, rag._index(rows)) == _bm25_from_scratch(q, rows), q
    finally:
        eb._exec("delete from rag_chunks where source like 'x-%'")
        rag._index_clear()


def test_bm25_index_tokenizes_each_chunk_once_until_reindex(client, monkeypatch):
    """A cold question tokenizes every chunk once, a warm one only the question, a row added
    outside reindex only itself; reindex clears the index and the next question starts over."""
    import llm_local
    import rag
    monkeypatch.setattr(llm_local, "embed", lambda text: None)
    monkeypatch.setattr(llm_local, "embed_many", lambda texts, **kw: [None] * len(texts))
    rag.reindex()
    n = _count()
    calls = []
    real_tok = rag._tok
    monkeypatch.setattr(rag, "_tok", lambda s: calls.append(s) or real_tok(s))

    rag._index_clear()
    rag.search("goal debt", k=3)
    assert len(calls) == n + 1                          # every chunk + the question
    calls.clear()
    rag.search("wealth retirement", k=3)
    assert calls == ["wealth retirement"]               # warm index: only the question

    eb._exec("insert into rag_chunks (id, source, ref, text, created_at, embedding) values (?,?,?,?,?,?)",
             (uuid.uuid4().hex, "x-new", "", "chunk added outside the reindex", "2026-01-01", None))
    try:
        calls.clear()
        rag.search("goal debt", k=3)
        assert sorted(calls) == sorted(["chunk added outside the reindex", "goal debt"])
    finally:
        eb._exec("delete from rag_chunks where source like 'x-%'")

    rag.reindex()
    assert rag._INDEX is None
    calls.clear()
    rag.search("goal debt", k=3)
    assert len(calls) == _count() + 1


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeEmbedServer:
    """Fake /v1/embeddings at the urlopen level: `input` as text or a list, data[i] with an index
    field in REVERSE order (the client must sort by index). lists=False mimics an older server
    without list `input`; fail_if(texts) breaks the chosen batch."""

    def __init__(self, lists=True, fail_if=None):
        self.lists, self.fail_if = lists, fail_if
        self.requests = []   # (input, timeout, Authorization header)

    def __call__(self, req, timeout=None):
        assert req.full_url.endswith("/embeddings")
        inp = json.loads(req.data)["input"]
        self.requests.append((inp, timeout, req.get_header("Authorization")))
        if isinstance(inp, str):
            return _FakeResp(json.dumps({"data": [{"index": 0, "embedding": _fake_embed(inp)}]}).encode())
        if not self.lists or (self.fail_if and self.fail_if(inp)):
            raise OSError("HTTP 400: input must be a string")
        data = [{"index": i, "embedding": _fake_embed(t)} for i, t in enumerate(inp)][::-1]
        return _FakeResp(json.dumps({"data": data}).encode())

    def batches(self):
        return [inp for inp, _, _ in self.requests if isinstance(inp, list)]

    def singles(self):
        return [inp for inp, _, _ in self.requests if isinstance(inp, str)]


def test_embed_many_orders_by_index_with_key_and_scaled_timeout(monkeypatch):
    """Vectors come back in input order (sorted by index, not by order in data), with the same
    key as embed() and a timeout growing with batch size; empty text is None without a request."""
    import llm_local
    server = _FakeEmbedServer()
    monkeypatch.setattr(llm_local.urllib.request, "urlopen", server)
    monkeypatch.setenv("LOCAL_EMBED_KEY", "test-key")
    texts = [f"chunk number {i} about the loan" for i in range(20)] + [""]
    out = llm_local.embed_many(texts, batch=16)
    assert out[:20] == [_fake_embed(t) for t in texts[:20]] and out[20] is None
    assert [len(b) for b in server.batches()] == [16, 4]
    assert all(auth == "Bearer test-key" for _, _, auth in server.requests)
    timeouts = [t for _, t, _ in server.requests]
    assert timeouts[0] > timeouts[1] >= 30
    assert llm_local.embed_many([]) == []


def test_embed_many_splits_batches_by_char_budget(monkeypatch):
    """A batch ends after `batch` texts or before exceeding `max_chars`; a text longer than the cap
    goes alone (as in embed()), and order and count of vectors match the input."""
    import llm_local
    server = _FakeEmbedServer()
    monkeypatch.setattr(llm_local.urllib.request, "urlopen", server)
    texts = ["a" * 40, "b" * 40, "c" * 40, "d" * 150, "e" * 10, "f" * 10, "g" * 10, "h" * 10]
    out = llm_local.embed_many(texts, batch=3, max_chars=100)
    assert out == [_fake_embed(t) for t in texts]
    assert server.batches() == [texts[0:2], [texts[2]], [texts[3]], texts[4:7], [texts[7]]]
    assert all(len(b) <= 3 and (len(b) == 1 or sum(map(len, b)) <= 100) for b in server.batches())
    # the default cap is the embedding server's token budget (ubatch 2048), about 6000 characters
    assert llm_local.EMBED_BATCH_CHARS == 6000


def test_embed_many_failed_batch_is_none_for_whole_batch(monkeypatch):
    """An HTTP error or an incomplete response for one batch gives None at each of its positions;
    the other batches keep their vectors."""
    import llm_local
    server = _FakeEmbedServer(fail_if=lambda inp: "broken" in inp)
    monkeypatch.setattr(llm_local.urllib.request, "urlopen", server)
    texts = ["t1", "t2", "broken", "t4", "t5", "t6"]
    out = llm_local.embed_many(texts, batch=2)
    assert out == [_fake_embed("t1"), _fake_embed("t2"), None, None, _fake_embed("t5"), _fake_embed("t6")]

    def short(req, timeout=None):   # the server drops one item: no guessing which is which
        inp = json.loads(req.data)["input"]
        return _FakeResp(json.dumps({"data": [{"index": i, "embedding": _fake_embed(t)}
                                              for i, t in enumerate(inp[:-1])]}).encode())

    monkeypatch.setattr(llm_local.urllib.request, "urlopen", short)
    assert llm_local.embed_many(["x", "y"]) == [None, None]


def _reindex_from_scratch(rag):
    """Reindex with nothing to carry over from the sha1 cache: every chunk must be embedded.
    Also returns (text, embedding) of the rows, sorted (texts may repeat)."""
    eb._exec("delete from rag_chunks")
    r = rag.reindex()
    return r, sorted((row["text"], row["embedding"]) for row in
                     eb._rows("select text, embedding from rag_chunks"))


def test_reindex_batches_embeddings_and_cuts_http_requests(client, monkeypatch):
    """On a server with list `input` the reindex sends two probes and one request per batch
    instead of one per chunk; each chunk gets the vector of its own text."""
    import llm_local
    import rag
    server = _FakeEmbedServer()
    monkeypatch.setattr(llm_local.urllib.request, "urlopen", server)
    r, stored = _reindex_from_scratch(rag)
    n = r["chunks"]
    assert n > 16 and r["embedded"] == n and r["reused"] == 0
    assert server.singles() == ["probe"]
    batches = server.batches()
    assert batches[0] == ["probe"]
    assert sorted(t for b in batches[1:] for t in b) == [t for t, _ in stored]   # each text once
    assert len(server.requests) == 2 + len(batches[1:]) < n / 2          # before batching: 1 + n
    assert all(len(b) <= 16 and (len(b) == 1 or sum(map(len, b)) <= llm_local.EMBED_BATCH_CHARS)
               for b in batches)
    assert all(emb == json.dumps(rag._normalize(_fake_embed(t))) for t, emb in stored)

    # reindex after editing one item: one new chunk, no batch probe
    import planner
    planner.set_settings({"analysis_one_change": "analysis after editing one item"})
    try:
        server.requests.clear()
        assert rag.reindex()["reused"] == n
        assert server.singles() == ["probe", f"[analysis · analysis_one_change · {date.today().isoformat()}] "
                                    "analysis_one_change: analysis after editing one item"]
        assert server.batches() == []
    finally:
        eb._exec("delete from app_settings where key = 'analysis_one_change'")

    old = _FakeEmbedServer(lists=False)   # older server: one request per chunk
    monkeypatch.setattr(llm_local.urllib.request, "urlopen", old)
    r_old, stored_old = _reindex_from_scratch(rag)
    assert r_old["embedded"] == r_old["chunks"] == n
    assert len(old.singles()) == 1 + n and len(old.batches()) == 1      # +1 failed batch probe
    assert stored_old == stored                                         # same vectors both ways


def test_reindex_failed_batch_falls_back_to_single_requests(client, monkeypatch):
    """A failed batch (e.g. over the context budget) falls back to embed() one by one for its own
    chunks only; the rest stay batched and the index is complete."""
    import llm_local
    import planner
    import rag
    planner.set_settings({"analysis_broken_batch": "analysis brokenbatch77 about a goal and a loan"})
    server = _FakeEmbedServer(fail_if=lambda inp: any("brokenbatch77" in t for t in inp))
    monkeypatch.setattr(llm_local.urllib.request, "urlopen", server)
    try:
        r, stored = _reindex_from_scratch(rag)
        failed = [b for b in server.batches() if any("brokenbatch77" in t for t in b)]
        assert len(failed) == 1
        assert sorted(server.singles()) == sorted(["probe"] + failed[0])
        assert r["embedded"] == r["chunks"] == len(stored)
        assert all(emb == json.dumps(rag._normalize(_fake_embed(t))) for t, emb in stored)
    finally:
        eb._exec("delete from app_settings where key = 'analysis_broken_batch'")
        rag.reindex()


def test_reindex_skips_batches_when_batch_vector_differs(client, monkeypatch):
    """An embed_many that returns a different vector for the probe than embed() (another model or
    different list handling) does not mix vectors in the index: everything goes through embed()."""
    import llm_local
    import rag
    singles = []
    monkeypatch.setattr(llm_local, "embed", lambda t: singles.append(t) or _fake_embed(t))
    monkeypatch.setattr(llm_local, "embed_many",
                        lambda texts, **kw: [[-x for x in _fake_embed(t)] for t in texts])
    r, stored = _reindex_from_scratch(rag)
    assert r["embedded"] == r["chunks"] == len(singles) - 1   # minus the probe
    assert all(emb == json.dumps(rag._normalize(_fake_embed(t))) for t, emb in stored)


def test_gather_indexes_fixed_expenses_and_totals(client):
    """Fixed expenses (archived = 0) and their total are in the index, archived ones are not;
    with no items there is no total chunk (zero is a false number, not missing data)."""
    import planner
    import rag
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(planner, "expense_summary", lambda: {
            "items": [], "total_mine": 0, "essential_mine": 0, "invoiceable_total": 0, "by_category": []})
        assert not any(s == "expense-total" for s, *_ in rag._gather())
    active = planner.add_expense_item({"name": "RAG test service", "category": "subscription-entertainment",
                                       "payer": "me", "amount": 43.0, "essential": False, "currency": "EUR"})
    archived = planner.add_expense_item({"name": "Old RAG service", "category": "subscription-other",
                                         "payer": "me", "amount": 9})
    planner.update_expense_item(archived, {"archived": 1})
    try:
        gathered = rag._gather()
        text = next(t for s, r, t, _ in gathered if s == "expense" and r == "RAG test service")
        assert "43 EUR/mo" in text and "subscription-entertainment" in text and "optional" in text
        assert not any(r == "Old RAG service" for s, r, *_ in gathered if s == "expense")
        total = next(t for s, r, t, _ in gathered if s == "expense-total")
        assert total.split("] ", 1)[1].startswith("Fixed expenses total") and "/mo" in total
        rag.reindex()
        hits = rag.search("RAG test service subscription", k=5)
        assert any(h["source"] == "expense" and h["ref"] == "RAG test service" for h in hits)
    finally:
        planner.delete_expense_item(active)
        planner.delete_expense_item(archived)


def test_write_during_reindex_keeps_rag_dirty(client, monkeypatch):
    """A write during a reindex (a lesson, an edit from another thread) must not get lost: the flag stays set."""
    import planner, rag
    monkeypatch.setattr("llm_local.embed", lambda t: None)
    real = rag._gather

    def gather_with_write():
        planner.set_settings({"rag_dirty": "1"})   # someone saved data mid-rebuild
        return real()
    monkeypatch.setattr(rag, "_gather", gather_with_write)
    rag.reindex()
    assert planner.get_setting("rag_dirty") == "1"


def test_failed_reindex_leaves_rag_dirty_set(client, monkeypatch):
    import planner, rag
    planner.set_settings({"rag_dirty": "1"})

    def boom():
        raise RuntimeError("failure while gathering")
    monkeypatch.setattr(rag, "_gather", boom)
    with pytest.raises(RuntimeError):
        rag.reindex()
    assert planner.get_setting("rag_dirty") == "1"


def _rank(hits, ref):
    return next((i + 1 for i, h in enumerate(hits) if h["ref"] == ref), None)


def test_record_date_and_header_rank_fresh_reminder_above_stale_wealth_note(client, monkeypatch):
    """An outdated wealth note beat a reminder about a newer state, because every app record got
    the reindex day in the index (the freshness bonus for all alike). Now the date is the
    record's: the note's from the audit log (last change to `notes`), the reminder's created_at."""
    import llm_local
    import planner
    import rag
    monkeypatch.setattr(llm_local, "embed", lambda text: None)   # lexical mode: BM25 + freshness
    monkeypatch.setattr(llm_local, "rerank", lambda *a, **kw: None)
    today = date.today()
    stale, edited, fresh = ((today - timedelta(days=n)).isoformat() for n in (700, 400, 3))
    due = (today + timedelta(days=9)).isoformat()
    # nearly equal lexical relevance (the note a hair better): age must decide the order
    item = planner.add_wealth_item({"name": "Demo RAG account", "kind": "savings",
                                    "notes": "demo account balance 11111"})
    reminder = planner.add_reminder({"title": "Demo RAG account deposit", "due_date": due,
                                     "note": "demo account balance 22222 after deposit"})
    query = "what is the demo RAG account balance"
    try:
        eb._exec("update wealth_items set created_at = ? where id = ?", (stale + "T10:00:00", item))
        # the latest note change sits in the audit log, newer than created_at: that date must win
        eb._exec("update app_audit set ts = ? where entity = 'wealth_item' and entity_id = ?",
                 (stale + "T10:00:00", item))
        planner.update_wealth_item(item, {"notes": "demo account balance 11111"})
        eb._exec("update app_audit set ts = ? where entity = 'wealth_item' and entity_id = ? "
                 "and action = 'update'", (edited + "T09:00:00", item))
        eb._exec("update reminders set created_at = ? where id = ?", (fresh + "T08:00:00", reminder))

        gathered = {(s, r): (t, d) for s, r, t, d in rag._gather()}
        note_text, note_date = gathered[("wealth", "Demo RAG account")]
        rem_text, rem_date = gathered[("reminder", "Demo RAG account deposit")]
        assert note_date == edited and rem_date == fresh          # not today's reindex date
        assert note_text.startswith(f"[wealth · Demo RAG account · {edited}] ")
        assert rem_text.startswith(f"[reminder · Demo RAG account deposit · {fresh} · due {due}] ")

        rag.reindex()
        assert {r["created_at"] for r in eb._rows(
            "select created_at from rag_chunks where ref = 'Demo RAG account' and source = 'wealth'")} == {edited}
        hits = rag.search(query, k=10)
        ranks = (_rank(hits, "Demo RAG account deposit"), _rank(hits, "Demo RAG account"))
        assert ranks[0] and ranks[1] and ranks[0] < ranks[1], f"ranks (reminder, note): {ranks}"
        ctx = rag.context_with_sources(query, k=10)[0]
        assert f"· {edited}]" in ctx and f"· {fresh} · due {due}]" in ctx
        # the header does not favour a type: with dates swapped the fresher record, the note, wins
        eb._exec("update rag_chunks set created_at = ? where source = 'wealth' and ref = 'Demo RAG account'",
                 (fresh,))
        eb._exec("update rag_chunks set created_at = ? where source = 'reminder' "
                 "and ref = 'Demo RAG account deposit'", (stale,))
        rag._index_clear()
        hits = rag.search(query, k=10)
        assert _rank(hits, "Demo RAG account") < _rank(hits, "Demo RAG account deposit")
    finally:
        eb._exec("delete from reminders where id = ?", (reminder,))
        planner.delete_wealth_item(item)
        eb._exec("delete from app_audit where entity_id in (?,?)", (item, reminder))
        rag.reindex()
