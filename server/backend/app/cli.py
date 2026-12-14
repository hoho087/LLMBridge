"""Host-side administration. Run inside the backend container:

    docker compose exec backend python -m app.cli pair --name "My iPhone"
    docker compose exec backend python -m app.cli devices
    docker compose exec backend python -m app.cli revoke <device-id>
    docker compose exec backend python -m app.cli info

The CLI opens the same SQLite file as the server (WAL mode allows both).
A revocation made here reaches a live connection within a few seconds,
when the server's watcher notices it.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime

from .config import Config
from .db import Database
from .identity import ServerIdentity
from .pairing import DEFAULT_TTL_SECONDS, create_token, pairing_uri
from .services.devices import list_devices, revoke_device


def _fmt_time(ms: int | None) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M") if ms else "-"


def cmd_pair(cfg: Config, db: Database, identity: ServerIdentity, args) -> int:
    if not cfg.public_url:
        print("LB_PUBLIC_URL is not set; the phone would not know where to connect.", file=sys.stderr)
        return 2
    import qrcode

    token = create_token(db, args.name, args.ttl)
    uri = pairing_uri(cfg.public_url, token, identity)
    qr = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(uri)
    qr.make(fit=True)
    qr.print_ascii(invert=True)
    print(f"\nScan with the LocalBridge app within {args.ttl // 60} minutes. Single use.")
    print(f"Server fingerprint: {identity.fingerprint}   (the app shows the same value)")
    if args.show_uri:
        print(f"\n{uri}")
    return 0


def cmd_devices(cfg: Config, db: Database, identity: ServerIdentity, args) -> int:
    devices = list_devices(db)
    if not devices:
        print("No paired devices.")
        return 0
    print(f"{'ID':32}  {'NAME':20}  {'FINGERPRINT':19}  {'PAIRED':16}  {'LAST SEEN':16}  STATUS")
    for d in devices:
        status = f"revoked {_fmt_time(d['revoked_at'])}" if d["revoked_at"] else "active"
        print(f"{d['id']:32}  {d['name'][:20]:20}  {d['fingerprint']:19}  "
              f"{_fmt_time(d['created_at']):16}  {_fmt_time(d['last_seen_at']):16}  {status}")
    return 0


def cmd_revoke(cfg: Config, db: Database, identity: ServerIdentity, args) -> int:
    if not revoke_device(db, args.device_id):
        print(f"No device with id {args.device_id}", file=sys.stderr)
        return 1
    print(f"Revoked {args.device_id}. Its live connection closes within a few seconds.")
    return 0


def cmd_info(cfg: Config, db: Database, identity: ServerIdentity, args) -> int:
    print(f"Public URL:         {cfg.public_url or '(LB_PUBLIC_URL not set)'}")
    print(f"Server fingerprint: {identity.fingerprint}")
    print(f"Data directory:     {cfg.data_dir}")
    print(f"TURN host:          {cfg.turn_host or '(not set: LAN only)'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="LocalBridge host administration")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("pair", help="create a one-time pairing QR code")
    p.add_argument("--name", default="", help="label for the device (shown in the device list)")
    p.add_argument("--ttl", type=int, default=DEFAULT_TTL_SECONDS, help="token lifetime in seconds")
    p.add_argument("--show-uri", action="store_true", help="also print the URI as text")
    p.set_defaults(func=cmd_pair)

    sub.add_parser("devices", help="list paired devices").set_defaults(func=cmd_devices)

    r = sub.add_parser("revoke", help="revoke a device")
    r.add_argument("device_id")
    r.set_defaults(func=cmd_revoke)

    sub.add_parser("info", help="show server identity and settings").set_defaults(func=cmd_info)

    args = parser.parse_args(argv)
    cfg = Config.from_env()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(cfg.db_path)
    identity = ServerIdentity.load_or_create(cfg.server_key_path)
    try:
        return args.func(cfg, db, identity, args)
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
