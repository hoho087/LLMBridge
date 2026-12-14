"""Paired-device management and revocation."""

from __future__ import annotations

import asyncio

from ..db import Database, now_ms
from ..identity import fingerprint
from ..peer import PeerManager
from ..rpc import NOT_FOUND, Dispatcher, RpcError, Session, param


def list_devices(db: Database) -> list[dict]:
    rows = db.all("SELECT * FROM devices ORDER BY created_at")
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "fingerprint": fingerprint(r["public_key"]),
            "created_at": r["created_at"],
            "last_seen_at": r["last_seen_at"],
            "revoked_at": r["revoked_at"],
        }
        for r in rows
    ]


def revoke_device(db: Database, device_id: str) -> bool:
    """Mark a device revoked. Returns False if no such device exists."""
    if db.one("SELECT 1 FROM devices WHERE id = ?", (device_id,)) is None:
        return False
    db.execute("UPDATE devices SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (now_ms(), device_id))
    return True


class DevicesService:
    def __init__(self, db: Database, peers: PeerManager):
        self.db = db
        self.peers = peers
        self._self_revoke: asyncio.Task | None = None

    def register(self, d: Dispatcher) -> None:
        d.register("devices.list", self.list)
        d.register("devices.revoke", self.revoke)

    async def list(self, session: Session, params: dict) -> dict:
        devices = list_devices(self.db)
        for dev in devices:
            dev["is_current"] = dev["id"] == session.device_id
            dev["online"] = self.peers.is_online(dev["id"])
        return {"devices": devices}

    async def revoke(self, session: Session, params: dict) -> dict:
        device_id = param(params, "device_id", str)
        if not revoke_device(self.db, device_id):
            raise RpcError(NOT_FOUND, "device not found")
        is_self = device_id == session.device_id
        if is_self:
            # Answer first, then hang up; otherwise the caller never learns it worked.
            self._self_revoke = asyncio.create_task(self._disconnect_later(device_id))
        else:
            await self.peers.disconnect(device_id)
        return {"ok": True, "self": is_self}

    async def _disconnect_later(self, device_id: str) -> None:
        await asyncio.sleep(0.5)
        await self.peers.disconnect(device_id)
