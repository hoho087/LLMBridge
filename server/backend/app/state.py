"""Wiring: build every component once and connect them."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from . import __version__, ice_filter
from .config import Config
from .db import Database, now_ms
from .identity import ServerIdentity
from .llm import LLMClient, LLMError
from .peer import PeerManager
from .rag.embedder import Embedder
from .rag.index import VectorIndex
from .rag.loop import RetrievalLoop
from .rag.retriever import Retriever
from .rpc import Dispatcher, Session
from .services.chat import ChatService
from .services.devices import DevicesService
from .services.documents import DocumentsService

log = logging.getLogger(__name__)


@dataclass
class AppContext:
    cfg: Config
    db: Database
    identity: ServerIdentity
    llm: LLMClient
    index: VectorIndex
    dispatcher: Dispatcher
    peers: PeerManager
    chat: ChatService
    documents: DocumentsService

    async def aclose(self) -> None:
        await self.chat.shutdown()
        await self.documents.shutdown()
        await self.peers.close_all()
        await self.llm.close()
        self.db.close()


def build_context(cfg: Config) -> AppContext:
    """Must be called from inside the running event loop (background tasks start here)."""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    ice_filter.install(cfg.ice_exclude_cidrs)

    db = Database(cfg.db_path)
    identity = ServerIdentity.load_or_create(cfg.server_key_path)
    llm = LLMClient(cfg)
    embedder = Embedder(cfg.embed_model, cfg.embed_query_prefix)
    index = VectorIndex(cfg.index_path, embedder.signature)
    if index.stale:
        log.warning("the vector index was built with %s but LB_EMBED_MODEL is now %s; "
                    "retrieval quality is degraded until `python -m app.cli reindex` is run",
                    index.built_with, embedder.signature)
    retriever = Retriever(db, embedder, index, cfg.rag_top_k, cfg.rag_min_score)

    dispatcher = Dispatcher()
    peers = PeerManager(cfg, db, dispatcher)
    loop = RetrievalLoop(llm, retriever, max_rounds=cfg.rag_rounds, max_sources=cfg.rag_max_sources)
    chat = ChatService(db, llm, loop)
    documents = DocumentsService(cfg, db, embedder, index)
    devices = DevicesService(db, peers)

    async def ping(session: Session, params: dict) -> dict:
        return {"server_time": now_ms()}

    async def server_info(session: Session, params: dict) -> dict:
        try:
            models, llm_error = await llm.list_models(), None
        except LLMError as exc:
            models, llm_error = [], str(exc)
        return {
            "version": __version__,
            "models": models,
            "default_model": cfg.llm_model or (models[0] if models else None),
            "llm_error": llm_error,
            "embed_model": cfg.embed_model,
            "indexed_chunks": index.size,
            "index_stale": index.stale,
            "server_fingerprint": identity.fingerprint,
        }

    dispatcher.register("ping", ping)
    dispatcher.register("server.info", server_info)
    chat.register(dispatcher)
    documents.register(dispatcher)
    devices.register(dispatcher)

    chat.recover()
    documents.recover()
    peers.start()

    return AppContext(cfg, db, identity, llm, index, dispatcher, peers, chat, documents)
