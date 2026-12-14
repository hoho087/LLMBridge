"""Drop chosen local addresses from ICE host candidates.

aioice (the ICE library under aiortc) offers every interface address as a host
candidate. On the home host that includes the Tailscale address (100.64.0.0/10) and Docker
bridges (172.16.0.0/12). Those candidates are harmless but make diagnostics
misleading: if the phone also runs Tailscale, ICE may "connect directly" through the
Tailscale tunnel instead of through real NAT traversal.

aioice has no option for this, so we wrap its module-level `get_host_addresses`,
which `Connection.gather_candidates` looks up by name at call time.
"""

from __future__ import annotations

import ipaddress
import logging

import aioice.ice

log = logging.getLogger(__name__)

_original = aioice.ice.get_host_addresses


def install(excluded_cidrs: tuple[str, ...]) -> None:
    networks = [ipaddress.ip_network(c, strict=False) for c in excluded_cidrs]
    if not networks:
        aioice.ice.get_host_addresses = _original
        return

    def filtered(use_ipv4: bool, use_ipv6: bool) -> list[str]:
        kept = []
        for addr in _original(use_ipv4=use_ipv4, use_ipv6=use_ipv6):
            ip = ipaddress.ip_address(addr)
            if any(ip.version == n.version and ip in n for n in networks):
                continue
            kept.append(addr)
        return kept

    aioice.ice.get_host_addresses = filtered
    log.info("ICE host candidates exclude %s", ", ".join(map(str, networks)))
