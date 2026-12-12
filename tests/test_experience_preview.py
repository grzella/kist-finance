"""Lesson preview before saving: the "Learn from this" click used to save a model-written lesson
at once, and the lesson then goes back into the context on similar questions. Now POST
/api/experience with preview only distills, and the save comes with the text the user approved
(and possibly edited), after the same sanitizing."""
import pytest

Q = "test-preview: overpay the loan or invest?"
LESSON = "Compare the loan rate with the investment return after capital gains tax, not gross."


@pytest.fixture
def exp(client, monkeypatch):
    import experience
    monkeypatch.setattr(experience, "distill", lambda q, a: LESSON)
    yield experience
    for e in experience.listing(1000):
        if e["question"] == Q:
            experience.delete(e["id"])


def ours(experience):
    return [e["lesson"] for e in experience.listing(1000) if e["question"] == Q]


def test_preview_returns_the_lesson_and_saves_nothing(client, exp):
    import llm_log
    lid = llm_log.record(Q, {"mode": "local", "local": {"ok": True, "text": "a"}})
    before = exp.listing(1000)
    r = client.post("/api/experience", json={"question": Q, "answer": "answer", "preview": True, "log_id": lid})
    assert r.status_code == 200 and r.get_json() == {"ok": True, "preview": True, "lesson": LESSON}
    assert exp.listing(1000) == before
    # a preview is not yet a "good answer": the rating comes only with the save
    assert next(x for x in llm_log.recent(50) if x["id"] == lid)["rating"] is None


def test_preview_never_saves_even_with_a_lesson_in_the_body(client, exp):
    r = client.post("/api/experience", json={"question": Q, "answer": "a", "lesson": LESSON, "preview": True})
    assert r.get_json()["preview"] is True and ours(exp) == []


def test_preview_without_a_lesson_says_so(client, exp, monkeypatch):
    monkeypatch.setattr(exp, "distill", lambda q, a: None)
    r = client.post("/api/experience", json={"question": Q, "answer": "a", "preview": True})
    assert r.status_code == 200 and r.get_json()["ok"] is False and ours(exp) == []


def test_approved_lesson_is_saved_rated_and_marks_rag_stale(client, exp):
    import llm_log
    import planner
    lid = llm_log.record(Q, {"mode": "local", "local": {"ok": True, "text": "a"}})
    planner.set_settings({"rag_dirty": ""})
    r = client.post("/api/experience", json={"question": Q, "lesson": LESSON, "log_id": lid})
    assert r.status_code == 200 and r.get_json() == {"ok": True, "lesson": LESSON}
    assert ours(exp) == [LESSON]
    assert planner.get_setting("rag_dirty") == "1"
    assert next(x for x in llm_log.recent(50) if x["id"] == lid)["rating"] == 1


def test_approve_itself_marks_rag_stale(client, exp):
    """Not only the after_request hook: a save at module level (a script, another endpoint) too."""
    import planner
    planner.set_settings({"rag_dirty": ""})
    assert exp.approve(Q, LESSON) == (LESSON, None)
    assert planner.get_setting("rag_dirty") == "1"


@pytest.mark.parametrize("edited", [
    # the review case: the last sentence without a period vanished silently while the UI said "learned"
    "  Check the total fund cost (TER) first. Then compare it with the benchmark",
    "  Check the cash buffer first, then overpay. E.g. three salaries. And then the rest without a period"])
def test_user_edited_lesson_without_final_period_is_saved_whole(client, exp, edited):
    r = client.post("/api/experience", json={"question": Q, "lesson": edited})
    saved = edited.strip() + "."
    assert r.status_code == 200 and r.get_json() == {"ok": True, "lesson": saved}
    assert ours(exp) == [saved]


def test_non_ascii_lowercase_after_a_period_is_not_a_new_sentence(client, exp):
    """[a-z] in _SENT_END did not catch a non-ASCII lowercase letter, so "rate. über" counted as two sentences."""
    text = "Compare the rate. über the long run, count the return after tax, not gross."
    assert exp.whole_sentences(text) == text
    assert client.post("/api/experience", json={"question": Q, "lesson": text}).status_code == 200
    assert ours(exp) == [text]


def test_sentence_closed_inside_quotes_is_a_whole_sentence(client, exp):
    assert exp.whole_sentences('Keep telling yourself "do not overpay."') == 'Keep telling yourself "do not overpay."'
    assert exp.whole_sentences("Count after tax (always.) Then cut off in") == "Count after tax (always.)"


def test_sanitation_that_would_change_the_text_returns_it_for_reapproval(client, exp):
    """Only what the human read is saved: when sanitizing would cut the approved text (here
    "etc." at the end does not count as a sentence end), 409 with a proposal and nothing in memory."""
    import planner
    planner.set_settings({"rag_dirty": ""})
    edited = "Keep a buffer of three salaries. Put the rest in treasury bonds etc."
    r = client.post("/api/experience", json={"question": Q, "lesson": edited})
    assert r.status_code == 409 and r.get_json()["ok"] is False
    assert r.get_json()["lesson"] == "Keep a buffer of three salaries." and ours(exp) == []
    assert planner.get_setting("rag_dirty") in ("", None)
    # the proposal approved a second time goes through unchanged
    again = client.post("/api/experience", json={"question": Q, "lesson": r.get_json()["lesson"]})
    assert again.status_code == 200 and ours(exp) == ["Keep a buffer of three salaries."]


def test_approved_lesson_is_capped_like_a_distilled_one(client, exp):
    long = "Check the loan margin at every reference rate change. " * 40
    r = client.post("/api/experience", json={"question": Q, "lesson": long})
    proposal = r.get_json()["lesson"]
    assert r.status_code == 409 and ours(exp) == []
    assert len(proposal) <= 1000 and proposal.endswith(".") and long.startswith(proposal)
    assert client.post("/api/experience", json={"question": Q, "lesson": proposal}).status_code == 200
    assert ours(exp) == [proposal]


@pytest.mark.parametrize("lesson", ["", "   ", "NONE", "None.", "none, no general lesson here",
                                    "**NONE**: no transferable lesson", "NONE of this transfers anywhere.",
                                    "too short.", None, 123, ["list"], {"a": "b"}])
def test_empty_none_or_garbage_lesson_is_rejected(client, exp, lesson):
    r = client.post("/api/experience", json={"question": Q, "lesson": lesson})
    assert r.status_code == 400 and r.get_json()["ok"] is False
    assert ours(exp) == []


def test_rejection_says_why(client, exp):
    def err(lesson):
        return client.post("/api/experience", json={"question": Q, "lesson": lesson}).get_json()["error"]
    assert "NONE" in err("none, no general lesson here")
    assert "short" in err("too short.") and "NONE" not in err("too short.")


@pytest.mark.parametrize("text", ["Nonetheless, compare the loan rate with the after-tax return first.",
                                  "None of these accounts should hold more than three months of expenses."])
def test_lesson_that_starts_with_a_none_word_is_not_a_refusal(client, exp, text):
    assert client.post("/api/experience", json={"question": Q, "lesson": text}).get_json()["ok"]
    assert ours(exp) == [text]


def test_trim_that_leaves_only_a_scrap_is_rejected(client, exp):
    # "e.g." at the end is not a sentence end, so whole sentences leave only "Yes."
    r = client.post("/api/experience", json={"question": Q, "lesson": "Yes. The rest of the lesson with examples, e.g."})
    assert r.status_code == 400 and "too little" in r.get_json()["error"] and ours(exp) == []


def test_preview_and_rejections_leave_the_memory_fresh(client, exp, monkeypatch):
    """A preview saves nothing, so it must not force a reindex before the next question
    (the after_request hook treated every POST /api/* as a data change)."""
    import planner
    planner.set_settings({"rag_dirty": ""})
    client.post("/api/experience", json={"question": Q, "answer": "a", "preview": True})
    monkeypatch.setattr(exp, "distill", lambda q, a: None)
    client.post("/api/experience", json={"question": Q, "answer": "a", "preview": True})
    client.post("/api/experience", json={"question": Q, "lesson": "NONE"})
    assert planner.get_setting("rag_dirty") in ("", None) and ours(exp) == []


def test_saving_and_deleting_a_lesson_still_mark_the_memory_stale(client, exp):
    import planner
    planner.set_settings({"rag_dirty": ""})
    assert client.post("/api/experience", json={"question": Q, "answer": "answer"}).get_json()["ok"]
    assert planner.get_setting("rag_dirty") == "1"
    planner.set_settings({"rag_dirty": ""})
    eid = next(e["id"] for e in exp.listing(1000) if e["question"] == Q)
    assert client.delete("/api/experiences/" + eid).status_code == 200
    assert planner.get_setting("rag_dirty") == "1" and ours(exp) == []


def test_without_preview_the_old_one_step_flow_still_saves(client, exp):
    r = client.post("/api/experience", json={"question": Q, "answer": "answer"})
    assert r.get_json() == {"ok": True, "lesson": LESSON} and ours(exp) == [LESSON]


def test_non_object_body_is_a_client_error(client, exp):
    assert client.post("/api/experience", json=["question", Q]).status_code == 400
    assert client.post("/api/experience", data="{", content_type="application/json").status_code == 400


def test_distill_uses_the_same_sanitation(client, monkeypatch):
    import experience
    import llm_local
    import planner
    monkeypatch.setattr(planner, "get_setting", lambda k: "local" if k == "ai_mode" else None)
    none_of = "None of these accounts should hold more than three months of expenses."
    for raw, want in (("NONE", None), ("  brief ", None), ("Yes. Then cut off without an end", None),
                      ("NONE of this transfers to other questions.", None), (none_of, none_of),
                      (LESSON + " And the rest cut", LESSON)):
        monkeypatch.setattr(llm_local, "chat", lambda *a, _r=raw, **k: _r)
        assert experience.distill("q", "a") == want == experience.clean_lesson(raw)
