"""WebSocket signaling: challenge-response authentication, then offer/answer.

Message flow (all JSON text frames):

    server -> {"type": "challenge", "v": 1, "nonce": N}
    client -> {"type": "auth", "device_id": D, "sig": sign_dev(LB-AUTH-v1 | N | D)}
    server -> {"type": "auth_ok", "ice_servers": [...], "device_name": ...}
    client -> {"type": "offer", "sdp": O, "sig": sign_dev(LB-SDP-v1 | N | offer | O)}
    server -> {"type": "answer", "sdp": A, "sig": sign_srv(LB-SDP-v1 | N | answer | sha256(O) | A)}
    client -> closes the socket once the DataChannel is open

Errors: {"type": "error", "code": ..., "message": ...} followed by close.

The path through Cloudflare, Caddy and frp can read these messages. The signatures,
checked against keys pinned during QR pairing, make sure it cannot change them —
in particular, it cannot swap the DTLS fingerprints inside the SDP.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from typing import TYPE_CHECKING

from fastapi import WebSocket, WebSocketDisconnect

from .db import now_ms
from .identity import CTX_AUTH, CTX_SDP, b64u_decode, b64u_encode, signed_message, verify
from .turn_creds import ice_servers_for

if TYPE_CHECKING:
    from .state import AppContext

log = logging.getLogger(__name__)

AUTH_TIMEOUT_SECONDS = 15
IDLE_TIMEOUT_SECONDS = 120
MAX_SDP_BYTES = 64 * 1024


class SignalingError(Exception):
    def __init__(self, code: str, message: str, close_code: int = 4400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.close_code = close_code


def _check_sig(public_key: bytes, message: bytes, sig_b64u: object) -> None:
    if not isinstance(sig_b64u, str):
        raise SignalingError("bad_request", "missing signature")
    try:
        signature = b64u_decode(sig_b64u)
    except ValueError:
        raise SignalingError("bad_request", "malformed signature")
    if not verify(public_key, message, signature):
        raise SignalingError("bad_signature", "signature does not verify", 4401)


def _load_device(ctx: "AppContext", device_id: object):
    if not isinstance(device_id, str):
        raise SignalingError("bad_request", "missing device_id")
    row = ctx.db.one("SELECT * FROM devices WHERE id = ?", (device_id,))
    if row is None:
        raise SignalingError("unknown_device", "device is not paired", 4401)
    if row["revoked_at"] is not None:
        raise SignalingError("revoked", "device has been revoked", 4403)
    return row


async def handle_signaling(ws: WebSocket, ctx: "AppContext") -> None:
    await ws.accept()
    nonce = b64u_encode(secrets.token_bytes(24))
    device_id = None
    try:
        await ws.send_json({"type": "challenge", "v": 1, "nonce": nonce})

        auth = await asyncio.wait_for(ws.receive_json(), AUTH_TIMEOUT_SECONDS)
        if not isinstance(auth, dict) or auth.get("type") != "auth":
            raise SignalingError("bad_request", "expected auth")
        device = _load_device(ctx, auth.get("device_id"))
        device_id = device["id"]
        _check_sig(device["public_key"], signed_message(CTX_AUTH, nonce, device_id), auth.get("sig"))

        ctx.db.execute("UPDATE devices SET last_seen_at = ? WHERE id = ?", (now_ms(), device_id))
        await ws.send_json({
            "type": "auth_ok",
            "device_id": device_id,
            "device_name": device["name"],
            "ice_servers": ice_servers_for(ctx.cfg, device_id),
            "server_time": now_ms(),
        })
        log.info("signaling: device %s authenticated", device_id)

        while True:
            msg = await asyncio.wait_for(ws.receive_json(), IDLE_TIMEOUT_SECONDS)
            kind = msg.get("type") if isinstance(msg, dict) else None
            if kind == "ping":
                await ws.send_json({"type": "pong", "server_time": now_ms()})
            elif kind == "offer":
                offer = msg.get("sdp")
                if not isinstance(offer, str) or len(offer.encode()) > MAX_SDP_BYTES:
                    raise SignalingError("bad_request", "missing or oversized sdp")
                device = _load_device(ctx, device_id)   # re-check: it may have been revoked meanwhile
                _check_sig(device["public_key"], signed_message(CTX_SDP, nonce, "offer", offer), msg.get("sig"))

                answer = await ctx.peers.accept_offer(device_id, offer)
                offer_hash = hashlib.sha256(offer.encode()).hexdigest()
                server_sig = ctx.identity.sign(signed_message(CTX_SDP, nonce, "answer", offer_hash, answer))
                await ws.send_json({"type": "answer", "sdp": answer, "sig": b64u_encode(server_sig)})
            elif kind == "bye":
                await ws.close()
                return
            else:
                raise SignalingError("bad_request", f"unexpected message type {kind!r}")

    except SignalingError as exc:
        log.info("signaling: device %s rejected: %s", device_id, exc.code)
        await _send_error_and_close(ws, exc.code, exc.message, exc.close_code)
    except asyncio.TimeoutError:
        await _send_error_and_close(ws, "timeout", "no message in time", 4408)
    except (WebSocketDisconnect, RuntimeError):
        pass   # client went away; the WebRTC connection, if any, lives on independently
    except ValueError:   # receive_json on a non-JSON frame
        await _send_error_and_close(ws, "bad_request", "invalid JSON", 4400)


async def _send_error_and_close(ws: WebSocket, code: str, message: str, close_code: int) -> None:
    try:
        await ws.send_json({"type": "error", "code": code, "message": message})
        await ws.close(code=close_code)
    except (WebSocketDisconnect, RuntimeError):
        pass
