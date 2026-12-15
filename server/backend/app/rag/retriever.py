"""Query-time retrieval: question -> BGE vector -> FAISS top-k -> chunk text from SQLite."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field

from ..db import Database
from .embedder import Embedder
from .index import VectorIndex


@dataclass
class Source:
    n: int                 # citation number used in the prompt, [n]
    document_id: str
    filename: str
    page: int | None
    score: float
    text: str
    # Internal: which chunks this passage covers (one, or several after expansion).
    chunk_id: int = field(default=0, repr=False)
    ords: tuple[int, int] = field(default=(0, 0), repr=False)

    def to_dict(self) -> dict:
        # The whole passage is kept: the model may have answered from any part of it, so the
        # citation must show exactly what the model saw.
        d = asdict(self)
        d.pop("chunk_id")
        d.pop("ords")
        d["score"] = round(self.score, 4)
        return d


class Retriever:
    def __init__(self, db: Database, embedder: Embedder, index: VectorIndex, top_k: int, min_score: float):
        self.db = db
        self.embedder = embedder
        self.index = index
        self.top_k = top_k
        self.min_score = min_score

    async def search(self, query: str, top_k: int | None = None) -> list[Source]:
        """Passages above the similarity threshold, best first, numbered 1..n."""
        if self.index.size == 0:
            return []
        vector = await asyncio.to_thread(self.embedder.embed_query, query)
        hits = await asyncio.to_thread(self.index.search, vector, top_k or self.top_k)
        hits = [(chunk_id, score) for chunk_id, score in hits if score >= self.min_score]
        if not hits:
            return []

        placeholders = ",".join("?" * len(hits))
        rows = self.db.all(
            f"""SELECT c.id, c.document_id, c.ord, c.page, c.text, d.filename
                FROM chunks c JOIN documents d ON d.id = c.document_id
                WHERE c.id IN ({placeholders}) AND d.status = 'ready'""",
            tuple(chunk_id for chunk_id, _ in hits),
        )
        by_id = {row["id"]: row for row in rows}
        sources: list[Source] = []
        for chunk_id, score in hits:   # hits are already sorted by descending score
            row = by_id.get(chunk_id)
            if row is None:
                continue
            sources.append(Source(
                n=len(sources) + 1,
                document_id=row["document_id"],
                filename=row["filename"],
                page=row["page"],
                score=score,
                text=row["text"],
                chunk_id=chunk_id,
                ords=(row["ord"], row["ord"]),
            ))
        return sources

    def neighbors(self, document_id: str, first: int, last: int) -> list[dict]:
        """Chunks of one document with ord in [first, last], in order."""
        rows = self.db.all(
            "SELECT id, ord, page, text FROM chunks WHERE document_id = ? AND ord BETWEEN ? AND ? ORDER BY ord",
            (document_id, first, last),
        )
        return [dict(r) for r in rows]
