"""Unit tests for the parts that must be exactly right: crypto, pairing, TURN creds, RPC, chunking."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app.db import Database
from app.identity import (
    CTX_PAIR,
    CTX_PAIRED,
    ServerIdentity,
    b64u_decode,
    b64u_encode,
    signed_message,
    verify,
)
from app.pairing import PairingError, create_token, pairing_uri, redeem
from app.rag.chunking import split_text
from app.rpc import Dispatcher, RpcError, param
from app.turn_creds import turn_credentials


def device_key():
    key = ec.generate_private_key(ec.SECP256R1())
    pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return key, pub


def sign(key, message: bytes) -> str:
    return b64u_encode(key.sign(message, ec.ECDSA(hashes.SHA256())))


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "t.db")
    yield d
    d.close()


@pytest.fixture
def identity(tmp_path):
    return ServerIdentity.load_or_create(tmp_path / "server_key.pem")


# ---- identity -------------------------------------------------------------------------------

def test_server_key_is_persistent_and_private(tmp_path):
    path = tmp_path / "k.pem"
    a = ServerIdentity.load_or_create(path)
    b = ServerIdentity.load_or_create(path)
    assert a.public_key_x963 == b.public_key_x963
    assert len(a.public_key_x963) == 65 and a.public_key_x963[0] == 4
    if hasattr(path, "stat") and __import__("os").name == "posix":
        assert path.stat().st_mode & 0o077 == 0


def test_signature_roundtrip_and_tamper(identity):
    msg = signed_message("CTX", "a", "multi\nline\nlast")
    sig = identity.sign(msg)
    assert verify(identity.public_key_x963, msg, sig)
    assert not verify(identity.public_key_x963, msg + b"x", sig)


def test_only_last_field_may_contain_newline():
    with pytest.raises(ValueError):
        signed_message("CTX", "bad\nfield", "last")


def test_b64u_roundtrip():
    for n in range(0, 40):
        data = bytes(range(n))
        assert b64u_decode(b64u_encode(data)) == data


# ---- pairing --------------------------------------------------------------------------------

def _pair(db, identity, token, key, pub, name="phone"):
    pub_b64 = b64u_encode(pub)
    return redeem(db, identity, token=token, device_name=name, public_key_b64u=pub_b64,
                  signature_b64u=sign(key, signed_message(CTX_PAIR, token, pub_b64)))


def test_pairing_happy_path(db, identity):
    token = create_token(db, "x")
    key, pub = device_key()
    result = _pair(db, identity, token, key, pub)
    # The phone verifies this with the server key it got from the QR code.
    assert verify(identity.public_key_x963,
                  signed_message(CTX_PAIRED, result.device_id, b64u_encode(pub)),
                  b64u_decode(result.server_signature))
    row = db.one("SELECT * FROM devices WHERE id = ?", (result.device_id,))
    assert row["public_key"] == pub


def test_token_is_single_use(db, identity):
    token = create_token(db)
    _pair(db, identity, token, *device_key())
    with pytest.raises(PairingError) as exc:
        _pair(db, identity, token, *device_key())
    assert exc.value.code == "token_used"


def test_expired_token(db, identity):
    token = create_token(db, ttl_seconds=-1)
    with pytest.raises(PairingError) as exc:
        _pair(db, identity, token, *device_key())
    assert exc.value.code == "token_expired"


def test_wrong_device_signature_rejected(db, identity):
    token = create_token(db)
    key, pub = device_key()
    other, _ = device_key()
    pub_b64 = b64u_encode(pub)
    with pytest.raises(PairingError) as exc:
        redeem(db, identity, token=token, device_name="x", public_key_b64u=pub_b64,
               signature_b64u=sign(other, signed_message(CTX_PAIR, token, pub_b64)))
    assert exc.value.code == "bad_signature"
    # A failed attempt must not burn the token.
    _pair(db, identity, token, key, pub)


def test_token_not_stored_in_clear(db, identity):
    token = create_token(db)
    stored = [r["token_hash"] for r in db.all("SELECT token_hash FROM pairing_tokens")]
    assert token not in stored
    assert hashlib.sha256(token.encode()).hexdigest() in stored


def test_pairing_uri_contains_pinned_key(identity):
    uri = pairing_uri("https://lb.example.com:8443", "tok", identity)
    assert uri.startswith("localbridge://pair?")
    assert b64u_encode(identity.public_key_x963) in uri


# ---- TURN -----------------------------------------------------------------------------------

def test_turn_rest_credentials_match_coturn_algorithm():
    username, credential = turn_credentials("s3cret", "dev1", 600, now=1_000_000)
    assert username == "1000600:dev1"
    expected = base64.b64encode(hmac.new(b"s3cret", b"1000600:dev1", hashlib.sha1).digest()).decode()
    assert credential == expected


# ---- chunking -------------------------------------------------------------------------------

def test_split_text_covers_everything_with_overlap():
    text = "。".join(f"第{i}句測試內容" for i in range(400))
    chunks = split_text(text, size=200, overlap=40)
    assert all(len(c) <= 200 for c in chunks)
    assert len(chunks) > 1
    # every sentence appears in at least one chunk
    for i in range(400):
        assert any(f"第{i}句" in c for c in chunks)


def test_split_short_text():
    assert split_text("  hello  ") == ["hello"]
    assert split_text("") == []


# ---- JSON-RPC -------------------------------------------------------------------------------

class FakeSession:
    device_id = "d"
    is_open = True

    def __init__(self):
        self.sent = []

    def notify(self, method, params):
        self.sent.append((method, params))


def run(coro):
    return asyncio.run(coro)


def test_rpc_dispatch():
    d = Dispatcher()

    async def add(session, params):
        return param(params, "a", int) + param(params, "b", int)

    async def boom(session, params):
        raise RpcError(-32004, "nope")

    d.register("add", add)
    d.register("boom", boom)
    s = FakeSession()

    ok = json.loads(run(d.handle(s, '{"jsonrpc":"2.0","id":1,"method":"add","params":{"a":2,"b":3}}')))
    assert ok == {"jsonrpc": "2.0", "id": 1, "result": 5}

    bad_type = json.loads(run(d.handle(s, '{"jsonrpc":"2.0","id":2,"method":"add","params":{"a":true,"b":3}}')))
    assert bad_type["error"]["code"] == -32602

    missing = json.loads(run(d.handle(s, '{"jsonrpc":"2.0","id":3,"method":"nope"}')))
    assert missing["error"]["code"] == -32601

    app_err = json.loads(run(d.handle(s, '{"jsonrpc":"2.0","id":4,"method":"boom"}')))
    assert app_err["error"] == {"code": -32004, "message": "nope"}

    assert run(d.handle(s, '{"jsonrpc":"2.0","method":"add","params":{"a":1,"b":1}}')) is None  # notification

    parse = json.loads(run(d.handle(s, "{not json")))
    assert parse["error"]["code"] == -32700

    batch = json.loads(run(d.handle(s, '[{"jsonrpc":"2.0","id":5,"method":"add","params":{"a":1,"b":1}}]')))
    assert batch == [{"jsonrpc": "2.0", "id": 5, "result": 2}]


# ---- paging and message-size limits ---------------------------------------------------------

from app.rpc import MAX_MESSAGE_BYTES, RESPONSE_TOO_LARGE  # noqa: E402
from app.services.paging import encoded_size, page_messages  # noqa: E402


def _msg(i: int, chars: int = 10) -> dict:
    return {"id": f"m{i}", "role": "assistant", "content": "字" * chars, "reasoning": "", "created_at": i}


def test_page_by_count_newest_first_returned_chronologically():
    rows = [_msg(i) for i in range(10, 0, -1)]          # newest first, like ORDER BY created_at DESC
    page, more = page_messages(rows[:4], limit=3)          # caller fetches limit + 1
    assert [m["id"] for m in page] == ["m8", "m9", "m10"]
    assert more is True
    page, more = page_messages(rows[:2], limit=3)
    assert more is False and len(page) == 2


def test_page_respects_byte_budget():
    # The reported failure: 30 messages × 3000 CJK chars ≈ 270 KB in one response.
    rows = [_msg(i, 3000) for i in range(30, 0, -1)]
    page, more = page_messages(rows, limit=40)
    assert more is True
    assert sum(encoded_size(m) for m in page) <= 160 * 1024
    assert page[-1]["id"] == "m30"                         # newest message always included


def test_single_oversized_message_is_truncated_not_dropped():
    huge = _msg(1, 200_000) | {"reasoning": "想" * 100_000}
    page, more = page_messages([huge], limit=40)
    assert len(page) == 1 and page[0]["truncated"] is True
    assert encoded_size(page[0]) <= 160 * 1024


def test_rpc_response_over_limit_becomes_error():
    d = Dispatcher()

    async def big(session, params):
        return "x" * (MAX_MESSAGE_BYTES + 10)

    d.register("big", big)
    out = json.loads(run(d.handle(FakeSession(), '{"jsonrpc":"2.0","id":9,"method":"big"}')))
    assert out["id"] == 9 and out["error"]["code"] == RESPONSE_TOO_LARGE
