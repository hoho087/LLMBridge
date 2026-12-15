"""Configuration from environment variables.

Every setting has an LB_ prefix. Defaults are chosen so the CLI and tests can run
without the network-facing settings; the code that needs a setting checks it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _str(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    raw = _str(name)
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = _str(name)
    return float(raw) if raw else default


def _bool(name: str, default: bool) -> bool:
    raw = _str(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _list(name: str) -> tuple[str, ...]:
    return tuple(p.strip() for p in _str(name).split(",") if p.strip())


@dataclass(frozen=True)
class Config:
    data_dir: Path
    public_url: str          # URL the phone uses for pairing/signaling, e.g. https://lb.example.com:8443
    bind_host: str
    bind_port: int

    llm_base_url: str        # OpenAI-compatible base URL, e.g. http://127.0.0.1:8080/v1
    llm_api_key: str
    llm_model: str           # empty = first model reported by /v1/models

    turn_host: str           # IP/host of coturn; empty = no STUN/TURN (LAN only)
    turn_port: int
    turn_secret: str         # coturn static-auth-secret (TURN REST API)
    turn_ttl: int            # lifetime of issued TURN credentials, seconds
    server_use_turn: bool    # whether the backend itself also gathers relay candidates

    ice_exclude_cidrs: tuple[str, ...]  # host candidates to drop, e.g. Tailscale/Docker ranges

    embed_model: str
    embed_query_prefix: str
    rag_top_k: int
    rag_min_score: float
    rag_rounds: int          # retrieval loop rounds; 0 = single search with the original question
    rag_max_sources: int     # passages given to the model after the loop
    max_upload_mb: int

    log_level: str

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            data_dir=Path(_str("LB_DATA_DIR", "./data")),
            public_url=_str("LB_PUBLIC_URL").rstrip("/"),
            bind_host=_str("LB_BIND_HOST", "127.0.0.1"),
            bind_port=_int("LB_BIND_PORT", 8000),
            llm_base_url=_str("LB_LLM_BASE_URL", "http://127.0.0.1:8080/v1").rstrip("/"),
            llm_api_key=_str("LB_LLM_API_KEY"),
            llm_model=_str("LB_LLM_MODEL"),
            turn_host=_str("LB_TURN_HOST"),
            turn_port=_int("LB_TURN_PORT", 3478),
            turn_secret=_str("LB_TURN_SECRET"),
            turn_ttl=_int("LB_TURN_TTL", 600),
            server_use_turn=_bool("LB_SERVER_USE_TURN", True),
            ice_exclude_cidrs=_list("LB_ICE_EXCLUDE_CIDRS"),
            embed_model=_str("LB_EMBED_MODEL", "BAAI/bge-m3"),
            embed_query_prefix=_str("LB_EMBED_QUERY_PREFIX"),
            rag_top_k=_int("LB_RAG_TOP_K", 6),
            rag_min_score=_float("LB_RAG_MIN_SCORE", 0.5),
            rag_rounds=_int("LB_RAG_ROUNDS", 3),
            rag_max_sources=_int("LB_RAG_MAX_SOURCES", 10),
            max_upload_mb=_int("LB_MAX_UPLOAD_MB", 50),
            log_level=_str("LB_LOG_LEVEL", "info"),
        )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "localbridge.db"

    @property
    def server_key_path(self) -> Path:
        return self.data_dir / "server_key.pem"

    @property
    def documents_dir(self) -> Path:
        return self.data_dir / "documents"

    @property
    def index_path(self) -> Path:
        return self.data_dir / "faiss.index"
