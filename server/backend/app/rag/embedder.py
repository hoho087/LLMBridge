"""BGE sentence embeddings on CPU (the GPU is fully used by the LLM).

The model loads lazily on first use, because importing torch and loading BGE-M3
takes several seconds and about 2 GB of RAM. Calls are blocking; callers run them
in a worker thread.
"""

from __future__ import annotations

import threading

import numpy as np


class Embedder:
    def __init__(self, model_name: str, query_prefix: str = "", device: str = "cpu"):
        self.model_name = model_name
        self.query_prefix = query_prefix
        self.device = device
        self._model = None
        self._lock = threading.Lock()

    @property
    def signature(self) -> str:
        """Identifies the vector space; an index built under another signature must be rebuilt."""
        return self.model_name

    def _load(self):
        with self._lock:
            if self._model is None:
                from sentence_transformers import SentenceTransformer

                self._model = SentenceTransformer(self.model_name, device=self.device)
        return self._model

    @property
    def dimension(self) -> int:
        model = self._load()
        get_dim = getattr(model, "get_embedding_dimension", None) or model.get_sentence_embedding_dimension
        return int(get_dim())

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return self._encode(texts)

    def embed_query(self, text: str) -> np.ndarray:
        return self._encode([self.query_prefix + text])[0]

    def _encode(self, texts: list[str]) -> np.ndarray:
        model = self._load()
        with self._lock:
            vectors = model.encode(
                texts,
                batch_size=16,
                normalize_embeddings=True,   # unit length, so inner product == cosine similarity
                convert_to_numpy=True,
                show_progress_bar=False,
            )
        return np.ascontiguousarray(vectors, dtype=np.float32)
