"""HTTP surface, reachable from the internet through Caddy and the FRP tunnel.

Only what must happen before a WebRTC connection exists lives here:
  GET  /healthz     liveness check for you and for monitoring
  POST /api/pair    redeem a QR pairing token
  WS   /ws/signal   signaling (see signaling.py)
Every business API lives on the DataChannel, so it can never travel through the VPS in clear.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .config import Config
from .pairing import PairingError, redeem
from .signaling import handle_signaling
from .state import AppContext, build_context

log = logging.getLogger(__name__)

PAIRING_HTTP_STATUS = {
    "bad_request": 400,
    "bad_signature": 400,
    "invalid_token": 404,
    "token_used": 409,
    "duplicate_key": 409,
    "token_expired": 410,
}


class PairRequest(BaseModel):
    token: str = Field(max_length=128)
    name: str = Field(default="", max_length=128)
    public_key: str = Field(max_length=256)    # base64url X9.63 P-256 point
    signature: str = Field(max_length=256)     # base64url DER ECDSA signature


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        ctx = build_context(cfg)
        app.state.ctx = ctx
        log.info("LocalBridge %s ready; server key fingerprint %s", __version__, ctx.identity.fingerprint)
        try:
            yield
        finally:
            await ctx.aclose()

    # No interactive docs: this app is exposed to the internet and has no public API to browse.
    app = FastAPI(title="LocalBridge", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "version": __version__}

    @app.post("/api/pair")
    async def pair(body: PairRequest) -> JSONResponse:
        ctx: AppContext = app.state.ctx
        try:
            result = redeem(ctx.db, ctx.identity, token=body.token, device_name=body.name,
                            public_key_b64u=body.public_key, signature_b64u=body.signature)
        except PairingError as exc:
            log.info("pairing rejected: %s", exc.code)
            return JSONResponse({"error": exc.code, "message": str(exc)},
                                status_code=PAIRING_HTTP_STATUS.get(exc.code, 400))
        log.info("paired new device %s (%s)", result.device_id, body.name)
        return JSONResponse({"device_id": result.device_id, "server_signature": result.server_signature})

    @app.websocket("/ws/signal")
    async def signal(ws: WebSocket) -> None:
        await handle_signaling(ws, app.state.ctx)

    return app
