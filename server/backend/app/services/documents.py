"""Document upload (chunked over the DataChannel) and indexing for RAG.

Upload protocol, three JSON-RPC calls:
  documents.upload_begin  {filename, size, sha256, mime?}  -> {upload_id, chunk_size}
  documents.upload_chunk  {upload_id, seq, data(base64)}   -> {received}
  documents.upload_finish {upload_id}                       -> {document_id, status}
Chunks must arrive in order (seq 0, 1, 2, ...); the DataChannel is reliable and
ordered, so a gap means a client bug, not packet loss. The whole file is checked
against its SHA-256 before it is accepted.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Config
from ..db import Database, new_id, now_ms
from ..rag.chunking import split_text
from ..rag.embedder import Embedder
from ..rag.extract import SUPPORTED_EXTENSIONS, ExtractError, extract_pages
from ..rag.index import VectorIndex
from ..rpc import CONFLICT, INVALID_PARAMS, NOT_FOUND, Dispatcher, RpcError, Session, param

log = logging.getLogger(__name__)

CHUNK_SIZE = 48 * 1024           # raw bytes per upload_chunk (base64 makes it ~64 KB on the wire)
UPLOAD_IDLE_SECONDS = 600


@dataclass
class Upload:
    id: str
    filename: str
    ext: str
    mime: str | None
    size: int
    sha256: str
    path: Path
    received: int = 0
    next_seq: int = 0
    hasher: "hashlib._Hash" = field(default_factory=hashlib.sha256)
    touched: float = field(default_factory=time.monotonic)


def safe_filename(name: str) -> str:
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f]", "", name).strip() or "document"
    return name[:200]


def _doc_out(row) -> dict:
    return {k: row[k] for k in ("id", "filename", "mime", "size", "status", "error", "chunk_count", "created_at")}


class DocumentsService:
    def __init__(self, cfg: Config, db: Database, embedder: Embedder, index: VectorIndex):
        self.cfg = cfg
        self.db = db
        self.embedder = embedder
        self.index = index
        self._uploads: dict[str, Upload] = {}
        self._index_lock = asyncio.Lock()     # embedding is CPU-heavy: one document at a time
        self._tasks: set[asyncio.Task] = set()
        self._indexing: set[str] = set()
        self.upload_dir = cfg.data_dir / "uploads"

    def register(self, d: Dispatcher) -> None:
        d.register("documents.upload_begin", self.upload_begin)
        d.register("documents.upload_chunk", self.upload_chunk)
        d.register("documents.upload_finish", self.upload_finish)
        d.register("documents.upload_abort", self.upload_abort)
        d.register("documents.list", self.list_documents)
        d.register("documents.delete", self.delete_document)

    def recover(self) -> None:
        """Finish indexing that a restart interrupted; drop half-received uploads."""
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.documents_dir.mkdir(parents=True, exist_ok=True)
        for stale in self.upload_dir.glob("*.part"):
            stale.unlink(missing_ok=True)
        for row in self.db.all("SELECT id FROM documents WHERE status = 'indexing'"):
            self._spawn_index(row["id"], session=None)

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # ---- upload -------------------------------------------------------------------------

    def _expire_uploads(self) -> None:
        cutoff = time.monotonic() - UPLOAD_IDLE_SECONDS
        for upload_id, up in list(self._uploads.items()):
            if up.touched < cutoff:
                self._discard(upload_id)

    def _discard(self, upload_id: str) -> None:
        up = self._uploads.pop(upload_id, None)
        if up:
            up.path.unlink(missing_ok=True)

    def _get_upload(self, params: dict) -> Upload:
        up = self._uploads.get(param(params, "upload_id", str))
        if up is None:
            raise RpcError(NOT_FOUND, "upload not found or expired")
        up.touched = time.monotonic()
        return up

    async def upload_begin(self, session: Session, params: dict) -> dict:
        self._expire_uploads()
        filename = safe_filename(param(params, "filename", str))
        ext = Path(filename).suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS:
            raise RpcError(INVALID_PARAMS, f"unsupported file type; allowed: {', '.join(sorted(SUPPORTED_EXTENSIONS))}")
        size = param(params, "size", int)
        if not 0 < size <= self.cfg.max_upload_mb * 1024 * 1024:
            raise RpcError(INVALID_PARAMS, f"size must be between 1 byte and {self.cfg.max_upload_mb} MB")
        sha256 = param(params, "sha256", str).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise RpcError(INVALID_PARAMS, "sha256 must be 64 hex characters")

        upload_id = new_id()
        path = self.upload_dir / f"{upload_id}.part"
        path.write_bytes(b"")
        self._uploads[upload_id] = Upload(upload_id, filename, ext, param(params, "mime", str, required=False),
                                          size, sha256, path)
        return {"upload_id": upload_id, "chunk_size": CHUNK_SIZE}

    async def upload_chunk(self, session: Session, params: dict) -> dict:
        up = self._get_upload(params)
        seq = param(params, "seq", int)
        if seq != up.next_seq:
            raise RpcError(CONFLICT, "unexpected chunk sequence", {"expected": up.next_seq})
        try:
            data = base64.b64decode(param(params, "data", str), validate=True)
        except binascii.Error:
            raise RpcError(INVALID_PARAMS, "data is not valid base64")
        if len(data) > CHUNK_SIZE or up.received + len(data) > up.size:
            raise RpcError(INVALID_PARAMS, "chunk too large")
        with up.path.open("ab") as f:
            f.write(data)
        up.hasher.update(data)
        up.received += len(data)
        up.next_seq += 1
        return {"received": up.received}

    async def upload_abort(self, session: Session, params: dict) -> dict:
        self._discard(param(params, "upload_id", str))
        return {"ok": True}

    async def upload_finish(self, session: Session, params: dict) -> dict:
        up = self._get_upload(params)
        self._uploads.pop(up.id, None)
        if up.received != up.size or up.hasher.hexdigest() != up.sha256:
            up.path.unlink(missing_ok=True)
            raise RpcError(CONFLICT, "file size or SHA-256 does not match; upload discarded")

        existing = self.db.one(
            "SELECT * FROM documents WHERE sha256 = ? AND status != 'failed'", (up.sha256,)
        )
        if existing:
            up.path.unlink(missing_ok=True)
            return {"document_id": existing["id"], "status": existing["status"], "duplicate": True}

        document_id = new_id()
        up.path.replace(self.cfg.documents_dir / f"{document_id}{up.ext}")
        self.db.execute(
            """INSERT INTO documents (id, filename, mime, size, sha256, status, created_at)
               VALUES (?, ?, ?, ?, ?, 'indexing', ?)""",
            (document_id, up.filename, up.mime, up.size, up.sha256, now_ms()),
        )
        self._spawn_index(document_id, session)
        return {"document_id": document_id, "status": "indexing", "duplicate": False}

    # ---- indexing -----------------------------------------------------------------------

    def _spawn_index(self, document_id: str, session: Session | None) -> None:
        task = asyncio.create_task(self._index_document(document_id, session))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _document_path(self, row) -> Path:
        return self.cfg.documents_dir / f"{row['id']}{Path(row['filename']).suffix.lower()}"

    async def _index_document(self, document_id: str, session: Session | None) -> None:
        def notify(status: str, **extra) -> None:
            if session is not None:
                session.notify("documents.status", {"document_id": document_id, "status": status, **extra})

        async with self._index_lock:
            row = self.db.one("SELECT * FROM documents WHERE id = ?", (document_id,))
            if row is None:
                return
            self._indexing.add(document_id)
            try:
                pages = await asyncio.to_thread(extract_pages, self._document_path(row))
                pieces = [(p.number, text) for p in pages for text in split_text(p.text)]
                if not pieces:
                    raise ExtractError("no text found in the document")
                notify("indexing", stage="embedding", chunks=len(pieces))

                # Idempotent: remove anything a previous, interrupted run left behind.
                old_ids = [r["id"] for r in self.db.all("SELECT id FROM chunks WHERE document_id = ?", (document_id,))]
                await asyncio.to_thread(self.index.remove, old_ids)
                self.db.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))

                vectors = await asyncio.to_thread(self.embedder.embed_documents, [t for _, t in pieces])
                ids: list[int] = []
                with self.db.transaction():
                    for ord_, (page, text) in enumerate(pieces):
                        cur = self.db.execute(
                            "INSERT INTO chunks (document_id, ord, page, text) VALUES (?, ?, ?, ?)",
                            (document_id, ord_, page, text),
                        )
                        ids.append(cur.lastrowid)
                await asyncio.to_thread(self.index.add, ids, vectors)
                await asyncio.to_thread(self.index.save)

                self.db.execute(
                    "UPDATE documents SET status = 'ready', error = NULL, chunk_count = ? WHERE id = ?",
                    (len(ids), document_id),
                )
                log.info("indexed document %s (%d chunks)", document_id, len(ids))
                notify("ready", chunks=len(ids))
            except asyncio.CancelledError:
                raise
            except (ExtractError, ValueError) as exc:
                self._fail(document_id, str(exc))
                notify("failed", error=str(exc))
            except Exception:
                log.exception("indexing %s failed", document_id)
                self._fail(document_id, "internal error")
                notify("failed", error="internal error")
            finally:
                self._indexing.discard(document_id)

    def _fail(self, document_id: str, error: str) -> None:
        self.db.execute("UPDATE documents SET status = 'failed', error = ? WHERE id = ?", (error, document_id))

    # ---- management ---------------------------------------------------------------------

    async def list_documents(self, session: Session, params: dict) -> dict:
        rows = self.db.all("SELECT * FROM documents ORDER BY created_at DESC")
        return {"documents": [_doc_out(r) for r in rows], "indexed_chunks": self.index.size}

    async def delete_document(self, session: Session, params: dict) -> dict:
        document_id = param(params, "id", str)
        row = self.db.one("SELECT * FROM documents WHERE id = ?", (document_id,))
        if row is None:
            raise RpcError(NOT_FOUND, "document not found")
        if document_id in self._indexing:
            raise RpcError(CONFLICT, "document is being indexed; try again when it finishes")
        ids = [r["id"] for r in self.db.all("SELECT id FROM chunks WHERE document_id = ?", (document_id,))]
        await asyncio.to_thread(self.index.remove, ids)
        await asyncio.to_thread(self.index.save)
        self.db.execute("DELETE FROM documents WHERE id = ?", (document_id,))   # chunks cascade
        self._document_path(row).unlink(missing_ok=True)
        return {"ok": True}
