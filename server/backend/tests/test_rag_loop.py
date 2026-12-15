"""Retrieval loop: query rewriting, follow-up rounds, expansion, merging and fallbacks."""

from __future__ import annotations

import asyncio
import json

from app.llm import LLMError
from app.rag.loop import RetrievalLoop, join_overlapping, parse_json_object
from app.rag.retriever import Source


def run(coro):
    return asyncio.run(coro)


class FakeLLM:
    """Returns scripted replies in order; records the prompts it saw."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[list[dict]] = []

    async def complete(self, messages, **kw):
        self.calls.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


class FakeRetriever:
    """Documents are lists of chunk texts; a query matches chunks containing any of its words."""

    def __init__(self, docs: dict[str, list[str]]):
        self.chunks = []      # (id, doc, ord, text)
        for doc, texts in docs.items():
            for ord_, text in enumerate(texts):
                self.chunks.append((len(self.chunks) + 1, doc, ord_, text))
        self.queries: list[str] = []

    async def search(self, query, top_k=None):
        self.queries.append(query)
        words = {w.lower() for w in query.split()}
        out = []
        for cid, doc, ord_, text in self.chunks:
            hit = sum(w in text.lower() for w in words)
            if hit:
                out.append(Source(n=0, document_id=doc, filename=f"{doc}.md", page=None, score=0.5 + hit / 100,
                                  text=text, chunk_id=cid, ords=(ord_, ord_)))
        out.sort(key=lambda s: -s.score)
        return out[:6]

    def neighbors(self, document_id, first, last):
        return [{"id": cid, "ord": o, "page": None, "text": t}
                for cid, d, o, t in self.chunks if d == document_id and first <= o <= last]


DOCS = {
    "arch": ["intro text about the system", "the f1 interface connects cu and du", "unrelated appendix"],
    "fh": ["fronthaul planes are control user sync and management", "split 7.2x places low phy in the ru",
           "the table below lists the functions", "fft and cyclic prefix are in the ru"],
}


def test_parse_json_object_tolerates_fences_and_thinking():
    assert parse_json_object('<think>hmm {"x":1}</think>```json\n{"queries": ["a"]}\n```') == {"queries": ["a"]}


def test_parse_json_object_salvages_almost_json():
    broken = '{"queries": ["Near-RT RIC "control loop" latency", "A1 interface",], "expand": [2, 3]}'
    obj = parse_json_object(broken)
    assert obj["queries"] == ['Near-RT RIC "control loop" latency', "A1 interface"]
    assert obj["expand"] == [2, 3]


def test_unreadable_planning_reply_is_retried():
    llm = FakeLLM("sorry, no", {"queries": ["fronthaul planes"]})
    retr = FakeRetriever(DOCS)
    _, steps = run(RetrievalLoop(llm, retr, max_rounds=1).run("q?", [], "m"))
    assert retr.queries == ["q?", "fronthaul planes"] and steps[0].note == ""


def test_join_overlapping_removes_chunker_overlap():
    assert join_overlapping("alpha beta gamma delta", "gamma delta epsilon") == "alpha beta gamma delta epsilon"
    assert join_overlapping("abc", "xyz") == "abc\nxyz"


def test_rewrite_then_stop_when_enough():
    llm = FakeLLM({"queries": ["f1 interface", "fronthaul planes"]}, {"enough": True})
    retr = FakeRetriever(DOCS)
    steps_seen = []
    sources, steps = run(RetrievalLoop(llm, retr, max_rounds=3).run(
        "請問那個介面叫什麼？", [{"role": "user", "content": "談 O-RAN"}], "m", steps_seen.append))
    assert retr.queries == ["請問那個介面叫什麼？", "f1 interface", "fronthaul planes"]
    assert [s.round for s in steps] == [1] and steps_seen == steps
    assert {s.filename for s in sources} == {"arch.md", "fh.md"}
    assert [s.n for s in sources] == list(range(1, len(sources) + 1))
    assert "談 O-RAN" in llm.calls[0][1]["content"]          # the planner saw the conversation


def test_follow_up_round_searches_only_new_queries_and_expands():
    llm = FakeLLM({"queries": ["split 7.2x"]},
                  {"enough": False, "queries": ["split 7.2x", "fft"], "expand": [1]},
                  {"enough": True})
    retr = FakeRetriever(DOCS)
    sources, steps = run(RetrievalLoop(llm, retr, max_rounds=3).run("which split?", [], "m"))
    assert len(steps) == 2
    assert steps[1].queries == ["fft"]                       # "split 7.2x" was already searched
    assert steps[1].expanded == ["fh.md"]
    fh = [s for s in sources if s.filename == "fh.md"]
    assert any("low phy" in s.text and "table below" in s.text for s in fh)


def test_planner_failure_falls_back_to_original_question():
    llm = FakeLLM(LLMError("down"), {"enough": True})
    retr = FakeRetriever(DOCS)
    sources, steps = run(RetrievalLoop(llm, retr, max_rounds=2).run("fronthaul planes", [], "m"))
    assert retr.queries == ["fronthaul planes"]
    assert "改寫失敗" in steps[0].note and sources


def test_rounds_zero_is_single_shot_without_model_calls():
    llm = FakeLLM()
    retr = FakeRetriever(DOCS)
    sources, steps = run(RetrievalLoop(llm, retr, max_rounds=0).run("f1 interface", [], "m"))
    assert llm.calls == [] and retr.queries == ["f1 interface"] and sources


def test_adjacent_chunks_merge_and_caps_apply():
    retr = FakeRetriever({"d": ["a x", "b x", "c x", "d x", "e x"]})
    llm = FakeLLM({"queries": []})
    sources, _ = run(RetrievalLoop(llm, retr, max_rounds=1, max_sources=10, per_document=1).run("x", [], "m"))
    assert len(sources) == 1                                  # per-document cap
    assert sources[0].ords == (0, 2)                          # at most 3 adjacent chunks merged
