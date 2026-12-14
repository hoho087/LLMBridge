"""Reference client: the iPhone app's protocol, in Python.

Useful for testing the server without the app, and for network diagnostics from
another machine (e.g. compare RTT on LAN, on a mobile hotspot, and with --relay).

    python tools/lbclient.py pair 'localbridge://pair?...'   [--name laptop]
    python tools/lbclient.py info                            [--relay]
    python tools/lbclient.py chat "你好"                     [--rag] [--effort off]
    python tools/lbclient.py upload notes.pdf
    python tools/lbclient.py docs | devices | revoke <id>

State (device key, id, server key) is kept in ./lbclient-state.json (mode 0600).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
from aiortc import (
    RTCConfiguration, RTCIceServer, RTCIceTransportPolicy, RTCPeerConnection, RTCSessionDescription,
)
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from websockets.asyncio.client import connect as ws_connect

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.identity import (  # noqa: E402  (same helpers as the server, so the bytes match)
    CTX_AUTH, CTX_PAIR, CTX_PAIRED, CTX_SDP, b64u_decode, b64u_encode, fingerprint, signed_message, verify,
)

STATE = Path(os.environ.get("LBCLIENT_STATE", "lbclient-state.json"))


# ---- state & keys ---------------------------------------------------------------------------

def load_state() -> dict:
    if not STATE.exists():
        sys.exit(f"{STATE} not found: run 'pair' first")
    return json.loads(STATE.read_text())


def save_state(state: dict) -> None:
    fd = os.open(STATE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f, indent=2)


def private_key(state: dict) -> ec.EllipticCurvePrivateKey:
    return serialization.load_pem_private_key(state["device_key_pem"].encode(), password=None)


def sign(state: dict, message: bytes) -> str:
    return b64u_encode(private_key(state).sign(message, ec.ECDSA(hashes.SHA256())))


# ---- pairing --------------------------------------------------------------------------------

def cmd_pair(args) -> None:
    q = parse_qs(urlparse(args.uri).query)
    url, token, server_key = q["u"][0], q["t"][0], b64u_decode(q["k"][0])
    print(f"server fingerprint: {fingerprint(server_key)}")

    key = ec.generate_private_key(ec.SECP256R1())
    pub = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    pub_b64 = b64u_encode(pub)
    sig = b64u_encode(key.sign(signed_message(CTX_PAIR, token, pub_b64), ec.ECDSA(hashes.SHA256())))

    resp = httpx.post(f"{url}/api/pair", json={"token": token, "name": args.name, "public_key": pub_b64,
                                               "signature": sig}, timeout=20)
    body = resp.json()
    if resp.status_code != 200:
        sys.exit(f"pairing failed: {resp.status_code} {body}")
    if not verify(server_key, signed_message(CTX_PAIRED, body["device_id"], pub_b64),
                  b64u_decode(body["server_signature"])):
        sys.exit("server signature does not match the key from the QR code: possible MITM, aborting")

    save_state({
        "url": url,
        "device_id": body["device_id"],
        "server_key": q["k"][0],
        "device_key_pem": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                            serialization.NoEncryption()).decode(),
    })
    print(f"paired as device {body['device_id']}; state saved to {STATE}")


# ---- connection -----------------------------------------------------------------------------

class Link:
    """Signaling + WebRTC + JSON-RPC, mirroring the app's ConnectionManager/RPCClient."""

    def __init__(self, state: dict, relay_only: bool = False):
        self.state = state
        self.relay_only = relay_only
        self.pc: RTCPeerConnection | None = None
        self.channel = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self.notifications: asyncio.Queue = asyncio.Queue()

    async def connect(self) -> None:
        t0 = time.perf_counter()
        ws_url = self.state["url"].replace("https://", "wss://").replace("http://", "ws://") + "/ws/signal"
        async with ws_connect(ws_url, max_size=2**20) as ws:
            challenge = json.loads(await ws.recv())
            nonce, device_id = challenge["nonce"], self.state["device_id"]
            await ws.send(json.dumps({"type": "auth", "device_id": device_id,
                                      "sig": sign(self.state, signed_message(CTX_AUTH, nonce, device_id))}))
            auth = json.loads(await ws.recv())
            if auth["type"] != "auth_ok":
                raise RuntimeError(f"auth failed: {auth}")

            ice = [RTCIceServer(urls=s["urls"], username=s.get("username"), credential=s.get("credential"))
                   for s in auth["ice_servers"]]
            # Same switch as the app's "force relay": gather and use only TURN relay candidates.
            policy = RTCIceTransportPolicy.RELAY if self.relay_only else RTCIceTransportPolicy.ALL
            self.pc = RTCPeerConnection(RTCConfiguration(iceServers=ice, iceTransportPolicy=policy))
            self.channel = self.pc.createDataChannel("rpc")
            opened = asyncio.get_running_loop().create_future()
            self.channel.on("open", lambda: opened.done() or opened.set_result(True))
            self.channel.on("message", self._on_message)

            await self.pc.setLocalDescription(await self.pc.createOffer())
            offer = self.pc.localDescription.sdp
            await ws.send(json.dumps({"type": "offer", "sdp": offer,
                                      "sig": sign(self.state, signed_message(CTX_SDP, nonce, "offer", offer))}))
            answer = json.loads(await ws.recv())
            if answer["type"] != "answer":
                raise RuntimeError(f"signaling failed: {answer}")
            offer_hash = hashlib.sha256(offer.encode()).hexdigest()
            if not verify(b64u_decode(self.state["server_key"]),
                          signed_message(CTX_SDP, nonce, "answer", offer_hash, answer["sdp"]),
                          b64u_decode(answer["sig"])):
                raise RuntimeError("answer signature invalid: possible MITM, aborting")
            await self.pc.setRemoteDescription(RTCSessionDescription(sdp=answer["sdp"], type="answer"))
            await asyncio.wait_for(opened, 30)
            await ws.send(json.dumps({"type": "bye"}))
        print(f"connected in {(time.perf_counter() - t0) * 1000:.0f} ms; signaling socket closed", file=sys.stderr)
        print(f"selected pair: {self.selected_pair()}", file=sys.stderr)

    def selected_pair(self) -> str:
        try:
            conn = self.pc.sctp.transport.transport._connection
            pair = next(iter(conn._nominated.values()))
            lc, rc = pair.local_candidate, pair.remote_candidate
            mode = "relay (TURN)" if "relay" in (lc.type, rc.type) else "direct"
            return f"{mode}: local {lc.type} {lc.host}:{lc.port} <-> remote {rc.type} {rc.host}:{rc.port}"
        except Exception as exc:
            return f"unknown ({exc})"

    def _on_message(self, raw) -> None:
        msg = json.loads(raw)
        if "id" in msg and msg["id"] in self._pending:
            self._pending.pop(msg["id"]).set_result(msg)
        elif "method" in msg:
            self.notifications.put_nowait(msg)

    async def call(self, method: str, **params):
        self._next_id += 1
        fut = asyncio.get_running_loop().create_future()
        self._pending[self._next_id] = fut
        self.channel.send(json.dumps({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}))
        msg = await asyncio.wait_for(fut, 60)
        if "error" in msg:
            raise RuntimeError(f"{method}: {msg['error']}")
        return msg["result"]

    async def close(self) -> None:
        if self.pc:
            await self.pc.close()


# ---- commands over the DataChannel ----------------------------------------------------------

async def cmd_info(link: Link, args) -> None:
    rtts = []
    for _ in range(args.pings):
        t = time.perf_counter()
        await link.call("ping")
        rtts.append((time.perf_counter() - t) * 1000)
    print(json.dumps(await link.call("server.info"), ensure_ascii=False, indent=2))
    print(f"RPC ping over DataChannel: min {min(rtts):.1f} / avg {sum(rtts)/len(rtts):.1f} / max {max(rtts):.1f} ms")


async def cmd_chat(link: Link, args) -> None:
    params = {"content": args.text, "use_rag": args.rag}
    if args.effort:
        params["reasoning_effort"] = args.effort
    if args.conversation:
        params["conversation_id"] = args.conversation
    started = await link.call("chat.send", **params)
    t0, first = time.perf_counter(), None
    while True:
        n = await asyncio.wait_for(link.notifications.get(), 600)
        p = n["params"]
        if p.get("message_id") != started["message_id"]:
            continue
        if n["method"] == "chat.sources":
            for s in p["sources"]:
                print(f"[{s['n']}] {s['filename']} p.{s['page']} score={s['score']}", file=sys.stderr)
        elif n["method"] == "chat.delta":
            first = first or time.perf_counter()
            if p.get("reasoning") and args.show_reasoning:
                print(p["reasoning"], end="", file=sys.stderr, flush=True)
            print(p.get("content", ""), end="", flush=True)
        elif n["method"] == "chat.done":
            print()
            ttft = f"{(first - t0) * 1000:.0f} ms" if first else "-"
            print(f"status={p['status']} error={p['error']} model={p['model']} TTFT={ttft} usage={p['usage']}",
                  file=sys.stderr)
            print(f"conversation_id={started['conversation_id']}", file=sys.stderr)
            return


async def cmd_upload(link: Link, args) -> None:
    data = Path(args.file).read_bytes()
    begin = await link.call("documents.upload_begin", filename=Path(args.file).name, size=len(data),
                            sha256=hashlib.sha256(data).hexdigest())
    size, t0 = begin["chunk_size"], time.perf_counter()
    for seq, off in enumerate(range(0, len(data), size)):
        await link.call("documents.upload_chunk", upload_id=begin["upload_id"], seq=seq,
                        data=base64.b64encode(data[off:off + size]).decode())
    done = await link.call("documents.upload_finish", upload_id=begin["upload_id"])
    secs = time.perf_counter() - t0
    print(f"uploaded {len(data)} bytes in {secs:.2f}s ({len(data) / secs / 1024:.0f} KiB/s): {done}")
    if done["status"] == "indexing":
        while True:
            n = await asyncio.wait_for(link.notifications.get(), 1800)
            if n["method"] == "documents.status" and n["params"]["document_id"] == done["document_id"]:
                print(n["params"])
                if n["params"]["status"] in ("ready", "failed"):
                    return


async def cmd_simple(link: Link, args) -> None:
    if args.command == "docs":
        result = await link.call("documents.list")
    elif args.command == "devices":
        result = await link.call("devices.list")
    elif args.command == "revoke":
        result = await link.call("devices.revoke", device_id=args.device_id)
    else:
        result = await link.call("conversations.list")
    print(json.dumps(result, ensure_ascii=False, indent=2))


async def run_connected(args, fn) -> None:
    link = Link(load_state(), relay_only=args.relay)
    try:
        await link.connect()
        await fn(link, args)
    finally:
        await link.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--relay", action="store_true", help="offer only TURN relay candidates")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("pair"); p.add_argument("uri"); p.add_argument("--name", default="lbclient")
    i = sub.add_parser("info"); i.add_argument("--pings", type=int, default=10)
    c = sub.add_parser("chat"); c.add_argument("text"); c.add_argument("--rag", action="store_true")
    c.add_argument("--effort"); c.add_argument("--conversation"); c.add_argument("--show-reasoning", action="store_true")
    u = sub.add_parser("upload"); u.add_argument("file")
    sub.add_parser("docs"); sub.add_parser("devices"); sub.add_parser("history")
    r = sub.add_parser("revoke"); r.add_argument("device_id")
    args = parser.parse_args()

    if args.command == "pair":
        cmd_pair(args)
        return
    fn = {"info": cmd_info, "chat": cmd_chat, "upload": cmd_upload}.get(args.command, cmd_simple)
    asyncio.run(run_connected(args, fn))


if __name__ == "__main__":
    main()
