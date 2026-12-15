"""FAISS vector index persisted to one file.

IndexFlatIP does exact (brute-force) inner-product search. With unit-length vectors
the inner product is the cosine similarity. IndexIDMap2 lets every vector carry the
SQLite `chunks.id`, so a document's vectors can be removed by id.

For a personal library (up to a few hundred thousand chunks) exact search takes
milliseconds; approximate indexes (IVF, HNSW) only pay off far beyond that.

A small JSON file next to the index records which embedding model produced the
vectors. Queries embedded by another model land in a different vector space, so such
an index is reported as stale until it is rebuilt (`python -m app.cli reindex`).
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import faiss
import numpy as np


class VectorIndex:
    def __init__(self, path: Path, signature: str = ""):
        self.path = path
        self.signature = signature            # embedder that queries and new documents will use
        self._lock = threading.Lock()
        self._index: faiss.IndexIDMap2 | None = None
        self.built_with = ""
        if path.exists():
            self._index = faiss.read_index(str(path))
            self.built_with = self._read_meta()

    @property
    def meta_path(self) -> Path:
        return self.path.with_name(self.path.name + ".json")

    def _read_meta(self) -> str:
        try:
            return json.loads(self.meta_path.read_text())["embedder"]
        except (OSError, ValueError, KeyError):
            # Written before the metadata file existed: the model cannot be known, assume the configured one.
            return self.signature

    @property
    def stale(self) -> bool:
        """True when the stored vectors came from another embedder than the configured one."""
        return bool(self.size and self.signature and self.built_with and self.built_with != self.signature)

    @property
    def size(self) -> int:
        return 0 if self._index is None else int(self._index.ntotal)

    @property
    def dimension(self) -> int | None:
        return None if self._index is None else int(self._index.d)

    def add(self, ids: list[int], vectors: np.ndarray) -> None:
        if not ids:
            return
        with self._lock:
            if self._index is None:
                self._index = faiss.IndexIDMap2(faiss.IndexFlatIP(vectors.shape[1]))
            if vectors.shape[1] != self._index.d:
                raise ValueError(
                    f"embedding dimension {vectors.shape[1]} does not match index dimension {self._index.d}; "
                    "the embedding model changed — delete faiss.index and re-upload documents"
                )
            self._index.add_with_ids(vectors, np.asarray(ids, dtype=np.int64))

    def remove(self, ids: list[int]) -> None:
        if not ids or self._index is None:
            return
        with self._lock:
            self._index.remove_ids(np.asarray(ids, dtype=np.int64))

    def search(self, query: np.ndarray, k: int) -> list[tuple[int, float]]:
        with self._lock:
            if self._index is None or self._index.ntotal == 0:
                return []
            scores, ids = self._index.search(query.reshape(1, -1).astype(np.float32), min(k, self._index.ntotal))
        return [(int(i), float(s)) for i, s in zip(ids[0], scores[0]) if i != -1]

    def save(self) -> None:
        with self._lock:
            if self._index is None:
                return
            tmp = self.path.with_suffix(".tmp")
            faiss.write_index(self._index, str(tmp))
            os.replace(tmp, self.path)   # atomic: a crash never leaves a half-written index
            if not self.built_with:
                self.built_with = self.signature
            if self.built_with:
                self.meta_path.write_text(json.dumps({"embedder": self.built_with}))
