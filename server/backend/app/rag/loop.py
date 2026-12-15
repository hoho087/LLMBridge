"""Multi-round retrieval: query rewriting, follow-up searches and passage expansion.

Round 1   The model rewrites the question into standalone search queries (pronouns resolved
          from the conversation, noise removed, sub-questions split, English terms added for
          an English-language library). The original question is always searched as well.
Round 2+  The model reviews the passages found so far and either declares them sufficient,
          asks for further searches (missing parts of the question), or asks to read the text
          around a passage that is cut off ("expand"). The loop stops when the model is
          satisfied, has nothing new to ask, or the round limit is reached.

Planning calls run with reasoning off and a small token budget. If a planning call fails the
loop degrades to what it already has (in the worst case: one search with the original
question, i.e. the single-shot behaviour), so a flaky model never breaks retrieval.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Callable

from ..llm import LLMClient, LLMError
from .retriever import Retriever, Source

log = logging.getLogger(__name__)

PLAN_PROMPT = """你負責為文件庫檢索撰寫搜尋查詢，不回答問題本身。
文件庫以英文技術文件為主（規格書、標準、技術說明），也有中文資料；檢索方式是語意向量比對。

根據對話與最新問題，寫出 1–4 條檢索查詢：
- 每條查詢必須獨立完整：把代名詞與省略的主詞換成對話中提到的具體名稱。
- 刪去與主題無關的字詞（情境描述、客套話、作答格式要求）。
- 問題包含多個子問題或比較多個對象時，每個子問題或對象各寫一條。
- 使用文件可能採用的正式術語與全名；中文問題至少附一條英文查詢。
- 查詢是一句描述性的句子或關鍵詞組，不要寫出答案。

只輸出 JSON，不要其他文字：{"queries": ["...", "..."]}"""

REVIEW_PROMPT = """你負責判斷目前檢索到的段落是否足以回答問題，不回答問題本身。
段落以 [n] 編號，每段都是較長文件中的一個片段。

只輸出 JSON，不要其他文字：
{"enough": true 或 false, "queries": ["還需要搜尋的新查詢"], "expand": [需要讀取前後文的段落編號]}

規則：
- 問題的每個部分都有段落直接支持時，enough 為 true，queries 與 expand 留空。
- 缺少的部分寫成新的查詢（最多 3 條，以英文為主），不要重複「已搜尋過的查詢」。
- 段落在關鍵處被截斷，或提到下文、表格、清單但片段中沒有內容時，把該段編號放入 expand（最多 2 個）。"""

HISTORY_FOR_PLANNING = 6        # earlier messages shown to the planner (for pronouns and topic)
HISTORY_CHARS = 600             # each truncated to this length
MAX_MERGED_CHUNKS = 3           # adjacent hits from one document are merged up to this many chunks
MAX_PASSAGE_CHARS = 4000        # expansion stops growing a passage beyond this


@dataclass
class Step:
    round: int
    queries: list[str]
    expanded: list[str] = field(default_factory=list)   # labels of passages whose context was read
    added: int = 0                                       # passages that were new in this round
    note: str = ""

    def to_dict(self) -> dict:
        return {"round": self.round, "queries": self.queries, "expanded": self.expanded,
                "added": self.added, "note": self.note}


def parse_json_object(text: str) -> dict:
    """The first JSON object in a model reply (tolerates thinking tags and code fences).

    Models occasionally emit almost-JSON (an unescaped quote inside a query, a trailing comma).
    Then the fields this module uses are recovered with patterns instead of failing the round.
    """
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in reply")
    body = text[start:end + 1]
    try:
        obj = json.loads(body)
    except json.JSONDecodeError:
        obj = _salvage(body)
    if not isinstance(obj, dict):
        raise ValueError("reply is not a JSON object")
    return obj


def _salvage(body: str) -> dict:
    out: dict = {}
    m = re.search(r'"queries"\s*:\s*\[(.*?)\]\s*(?:,\s*"|\}\s*$)', body, re.S)
    if m:
        # One query per quoted item; items are separated by '", "' even when a query has quotes.
        items = re.split(r'"\s*,\s*"', m.group(1).strip().rstrip(",").strip().strip('"'))
        out["queries"] = [i.replace('\\"', '"') for i in items if i.strip()]
    m = re.search(r'"enough"\s*:\s*(true|false)', body)
    if m:
        out["enough"] = m.group(1) == "true"
    m = re.search(r'"expand"\s*:\s*\[([^\]]*)\]', body)
    if m:
        out["expand"] = [int(n) for n in re.findall(r"\d+", m.group(1))]
    if not out:
        raise ValueError("unparseable reply")
    return out


def _strings(value, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    out = [re.sub(r"\s+", " ", v).strip() for v in value if isinstance(v, str)]
    return [v[:300] for v in out if v][:limit]


def _key(query: str) -> str:
    return re.sub(r"[\W_]+", "", query.lower())


def join_overlapping(a: str, b: str, max_overlap: int = 400) -> str:
    """Concatenate consecutive chunks, dropping the overlap the chunker put between them."""
    for size in range(min(max_overlap, len(a), len(b)), 10, -1):
        if a.endswith(b[:size]):
            return a + b[size:]
    return a + "\n" + b


def label(source: Source) -> str:
    return source.filename + (f" p.{source.page}" if source.page else "")


class RetrievalLoop:
    def __init__(self, llm: LLMClient, retriever: Retriever, *, max_rounds: int = 3, max_sources: int = 10,
                 per_document: int = 4):
        self.llm = llm
        self.retriever = retriever
        self.max_rounds = max_rounds          # 0 = original question only, no model calls
        self.max_sources = max_sources
        self.per_document = per_document

    async def run(self, question: str, history: list[dict], model: str,
                  on_step: Callable[[Step], None] | None = None) -> tuple[list[Source], list[Step]]:
        pool: dict[int, Source] = {}          # chunk_id -> best passage containing it
        searched: dict[str, str] = {}         # normalised -> query
        steps: list[Step] = []

        def report(step: Step) -> None:
            steps.append(step)
            if on_step:
                on_step(step)

        # ---- round 1: rewrite --------------------------------------------------------------
        queries, note = [question], ""
        if self.max_rounds > 0:
            try:
                queries += await self._plan(question, history, model)
            except (LLMError, ValueError) as exc:
                log.warning("query rewriting failed: %s", exc)
                note = "查詢改寫失敗，只用原問題檢索"
        queries = self._fresh(queries, searched, limit=5)
        added = await self._search(queries, pool)
        report(Step(1, queries, added=added, note=note))

        # ---- rounds 2..n: review, search more, expand --------------------------------------
        for rnd in range(2, self.max_rounds + 1):
            selected = self._select(pool)
            try:
                decision = await self._review(question, selected, list(searched.values()), model)
            except (LLMError, ValueError) as exc:
                log.warning("retrieval review failed: %s", exc)
                steps[-1].note = (steps[-1].note + "；" if steps[-1].note else "") + "檢查結果失敗，停止追加檢索"
                break
            if decision.get("enough") is True:
                break
            new_queries = self._fresh(_strings(decision.get("queries"), 3), searched, limit=3)
            wanted = [n for n in decision.get("expand") or [] if isinstance(n, int) and 1 <= n <= len(selected)][:2]
            if not new_queries and not wanted:
                break
            added = await self._search(new_queries, pool)
            expanded = [label(selected[n - 1]) for n in wanted if self._expand(selected[n - 1], pool)]
            if not new_queries and not expanded:
                break
            report(Step(rnd, new_queries, expanded=expanded, added=added))

        final = self._select(pool)
        for i, s in enumerate(final, start=1):
            s.n = i
        return final, steps

    # ---- model calls -----------------------------------------------------------------------

    async def _plan(self, question: str, history: list[dict], model: str) -> list[str]:
        convo = "\n".join(f"{'使用者' if m['role'] == 'user' else '助理'}：{m['content'][:HISTORY_CHARS]}"
                          for m in history[-HISTORY_FOR_PLANNING:])
        user = (f"先前的對話：\n{convo}\n\n" if convo else "") + f"最新問題：{question}"
        reply = await self._ask(PLAN_PROMPT, user, model)
        return _strings(reply.get("queries"), 4)

    async def _review(self, question: str, selected: list[Source], searched: list[str], model: str) -> dict:
        passages = "\n\n".join(f"[{i}] 《{label(s)}》\n{s.text}" for i, s in enumerate(selected, start=1))
        user = (f"問題：{question}\n\n已搜尋過的查詢：\n" + "\n".join(f"- {q}" for q in searched)
                + "\n\n目前的段落：\n" + (passages or "（沒有任何段落超過相似度門檻）"))
        return await self._ask(REVIEW_PROMPT, user, model)

    async def _ask(self, system: str, user: str, model: str) -> dict:
        """A planning call; one retry when the reply cannot be read at all."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        for attempt in (1, 2):
            reply = await self.llm.complete(messages, model=model, reasoning_effort="off", max_tokens=400)
            try:
                return parse_json_object(reply)
            except ValueError:
                if attempt == 2:
                    raise
                log.info("planning reply unreadable, retrying: %r", reply[:200])
        raise AssertionError("unreachable")

    # ---- retrieval -------------------------------------------------------------------------

    @staticmethod
    def _fresh(queries: list[str], searched: dict[str, str], limit: int) -> list[str]:
        out = []
        for q in queries:
            k = _key(q)
            if k and k not in searched:
                searched[k] = q
                out.append(q)
        return out[:limit]

    async def _search(self, queries: list[str], pool: dict[int, Source]) -> int:
        added = 0
        for q in queries:
            for s in await self.retriever.search(q):
                held = pool.get(s.chunk_id)
                if held is None:
                    pool[s.chunk_id] = s
                    added += 1
                elif s.score > held.score:
                    held.score = s.score
        return added

    def _expand(self, source: Source, pool: dict[int, Source]) -> bool:
        if len(source.text) >= MAX_PASSAGE_CHARS:
            return False
        first, last = source.ords
        rows = self.retriever.neighbors(source.document_id, first - 1, last + 1)
        if len(rows) <= last - first + 1:
            return False                     # nothing before or after
        text = rows[0]["text"]
        for row in rows[1:]:
            text = join_overlapping(text, row["text"])
        held = pool.setdefault(source.chunk_id, source)
        held.text, held.ords, held.page = text, (rows[0]["ord"], rows[-1]["ord"]), rows[0]["page"] or held.page
        # Chunks now inside this passage no longer stand on their own.
        covered = {r["id"] for r in rows} - {source.chunk_id}
        for cid in covered:
            other = pool.pop(cid, None)
            if other is not None:
                held.score = max(held.score, other.score)
        return True

    def _select(self, pool: dict[int, Source]) -> list[Source]:
        """Best passages: adjacent chunks of one document merged, a per-document cap, a total cap."""
        by_doc: dict[str, list[Source]] = {}
        for s in pool.values():
            by_doc.setdefault(s.document_id, []).append(s)
        merged: list[Source] = []
        for items in by_doc.values():
            items.sort(key=lambda s: s.ords[0])
            run: Source | None = None
            for s in items:
                if (run is not None and s.ords[0] <= run.ords[1] + 1
                        and s.ords[1] - run.ords[0] < MAX_MERGED_CHUNKS
                        and len(run.text) + len(s.text) <= MAX_PASSAGE_CHARS):
                    if s.ords[1] > run.ords[1]:
                        run.text = join_overlapping(run.text, s.text)
                        run.ords = (run.ords[0], s.ords[1])
                    run.score = max(run.score, s.score)
                    continue
                run = Source(n=0, document_id=s.document_id, filename=s.filename, page=s.page, score=s.score,
                             text=s.text, chunk_id=s.chunk_id, ords=s.ords)
                merged.append(run)
        merged.sort(key=lambda s: -s.score)
        out: list[Source] = []
        per_doc: dict[str, int] = {}
        for s in merged:
            if per_doc.get(s.document_id, 0) >= self.per_document:
                continue
            per_doc[s.document_id] = per_doc.get(s.document_id, 0) + 1
            out.append(s)
            if len(out) >= self.max_sources:
                break
        return out
