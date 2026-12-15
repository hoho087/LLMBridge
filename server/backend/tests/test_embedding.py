"""The vector index records which embedding model built it."""

from __future__ import annotations

import numpy as np

from app.rag.index import VectorIndex


def unit(n: int, dim: int = 4) -> np.ndarray:
    v = np.random.default_rng(n).normal(size=(1, dim)).astype(np.float32)
    return v / np.linalg.norm(v)


def test_index_records_model_and_detects_switch(tmp_path):
    path = tmp_path / "faiss.index"
    idx = VectorIndex(path, "model-a")
    idx.add([1], unit(1))
    idx.save()
    assert VectorIndex(path, "model-a").stale is False
    switched = VectorIndex(path, "model-b")
    assert switched.stale is True and switched.built_with == "model-a"
    # Adding documents to a stale index keeps its true origin.
    switched.add([2], unit(2))
    switched.save()
    assert VectorIndex(path, "model-b").stale is True


def test_index_without_metadata_is_assumed_current(tmp_path):
    path = tmp_path / "faiss.index"
    idx = VectorIndex(path, "model-a")
    idx.add([1], unit(1))
    idx.save()
    idx.meta_path.unlink()                                   # an index from before the metadata file
    reopened = VectorIndex(path, "model-a")
    assert reopened.stale is False
    reopened.save()
    assert reopened.meta_path.exists()


def test_empty_index_is_never_stale(tmp_path):
    assert VectorIndex(tmp_path / "faiss.index", "model-b").stale is False
