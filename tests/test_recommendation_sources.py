"""The AI opinion on recommendations carries sources (the sources field from
rag.context_with_sources), like /api/llm/ask: recs.js renders sourcesCard under the opinion,
and without the field in the stored opinion the card would never show."""


def test_recommendation_opinion_returns_and_stores_sources(client, monkeypatch):
    import ai_answer
    import rag
    used = [{"source": "goal", "ref": "Cushion", "date": "2026-10-20", "score": 0.61},
            {"source": "experience", "ref": "a" * 32, "date": "2026-10-01", "score": 0.4}]
    monkeypatch.setattr(rag, "reindex", lambda: {})
    monkeypatch.setattr(rag, "context_with_sources", lambda q, **k: ("[goal · Cushion] context", used))
    monkeypatch.setattr(ai_answer, "ask_local", lambda ask, system, **k: ("I agree with the buffer.", False, ""))
    r = client.post("/api/recommendation/ai").get_json()
    assert r["text"] == "I agree with the buffer." and r["sources"] == used
    assert client.get("/api/recommendation/ai").get_json()["sources"] == used
