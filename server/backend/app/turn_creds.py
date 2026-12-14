"""Short-lived TURN credentials (the "TURN REST API", draft-uberti-behave-turn-rest).

coturn runs with `use-auth-secret` and shares `static-auth-secret` with this backend.
No user database is needed on the VPS:

    username   = "<unix-expiry>:<device-id>"
    credential = base64( HMAC-SHA1(secret, username) )

coturn recomputes the HMAC and rejects the request once the expiry has passed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time

from .config import Config


def turn_credentials(secret: str, user: str, ttl_seconds: int, now: float | None = None) -> tuple[str, str]:
    expiry = int(now if now is not None else time.time()) + ttl_seconds
    username = f"{expiry}:{user}"
    digest = hmac.new(secret.encode("utf-8"), username.encode("utf-8"), hashlib.sha1).digest()
    return username, base64.b64encode(digest).decode("ascii")


def ice_servers_for(cfg: Config, device_id: str) -> list[dict]:
    """ICE server list in the W3C RTCIceServer shape, sent to the phone in auth_ok."""
    if not cfg.turn_host:
        return []
    host_port = f"{cfg.turn_host}:{cfg.turn_port}"
    servers: list[dict] = [{"urls": [f"stun:{host_port}"]}]
    if cfg.turn_secret:
        username, credential = turn_credentials(cfg.turn_secret, device_id, cfg.turn_ttl)
        servers.append({
            "urls": [f"turn:{host_port}?transport=udp", f"turn:{host_port}?transport=tcp"],
            "username": username,
            "credential": credential,
        })
    return servers
