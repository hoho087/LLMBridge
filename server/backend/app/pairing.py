"""One-time QR pairing.

The host operator creates a token with the CLI. The QR code carries
  - the signaling URL,
  - the token (single use, short-lived, only its SHA-256 is stored),
  - the server's public key, which the phone pins.
Because the QR code goes from screen to camera, nobody on the network path can alter it.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

from .db import Database, new_id, now_ms
from .identity import (
    CTX_PAIR,
    CTX_PAIRED,
    ServerIdentity,
    b64u_decode,
    b64u_encode,
    load_public_key,
    signed_message,
    verify,
)

DEFAULT_TTL_SECONDS = 600
MAX_DEVICE_NAME = 64


class PairingError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PairingResult:
    device_id: str
    server_signature: str   # base64url DER over CTX_PAIRED | device_id | device public key


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def create_token(db: Database, name_hint: str = "", ttl_seconds: int = DEFAULT_TTL_SECONDS) -> str:
    token = b64u_encode(secrets.token_bytes(32))
    created = now_ms()
    db.execute(
        "INSERT INTO pairing_tokens (token_hash, name_hint, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (_hash_token(token), name_hint, created, created + ttl_seconds * 1000),
    )
    # Housekeeping: forget tokens that expired more than a day ago.
    db.execute("DELETE FROM pairing_tokens WHERE expires_at < ?", (created - 86_400_000,))
    return token


def pairing_uri(public_url: str, token: str, identity: ServerIdentity) -> str:
    query = urlencode({
        "v": "1",
        "u": public_url,
        "t": token,
        "k": b64u_encode(identity.public_key_x963),
    })
    return f"localbridge://pair?{query}"


def redeem(
    db: Database,
    identity: ServerIdentity,
    *,
    token: str,
    device_name: str,
    public_key_b64u: str,
    signature_b64u: str,
) -> PairingResult:
    try:
        public_key = b64u_decode(public_key_b64u)
        signature = b64u_decode(signature_b64u)
        load_public_key(public_key)
    except ValueError as exc:
        raise PairingError("bad_request", f"malformed key or signature: {exc}") from exc

    # The device proves it holds the private key for the public key it registers.
    if not verify(public_key, signed_message(CTX_PAIR, token, public_key_b64u), signature):
        raise PairingError("bad_signature", "device signature does not verify")

    name = (device_name or "").strip()[:MAX_DEVICE_NAME] or "iPhone"
    now = now_ms()
    device_id = new_id()

    with db.transaction():
        row = db.one("SELECT * FROM pairing_tokens WHERE token_hash = ?", (_hash_token(token),))
        if row is None:
            raise PairingError("invalid_token", "unknown pairing token")
        if row["used_at"] is not None:
            raise PairingError("token_used", "pairing token was already used")
        if row["expires_at"] < now:
            raise PairingError("token_expired", "pairing token has expired")
        if db.one("SELECT 1 FROM devices WHERE public_key = ?", (public_key,)):
            raise PairingError("duplicate_key", "this device key is already registered")

        db.execute(
            "INSERT INTO devices (id, name, public_key, created_at) VALUES (?, ?, ?, ?)",
            (device_id, name, public_key, now),
        )
        db.execute(
            "UPDATE pairing_tokens SET used_at = ?, device_id = ? WHERE token_hash = ?",
            (now, device_id, row["token_hash"]),
        )

    server_sig = identity.sign(signed_message(CTX_PAIRED, device_id, public_key_b64u))
    return PairingResult(device_id=device_id, server_signature=b64u_encode(server_sig))
