"""One TIS bus connection per UDP port, shared by every config entry that talks over the TIS bus.

TIS IP gateways answer to UDP port 6000 on this machine. If a TIS bus entry and a VRF entry each opened
their own socket on that port, the operating system would hand each reply to only one of them, and the
other would wait in vain. So entries borrow the same connection and the last one to let go closes it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.core import HomeAssistant
from tis_smartbus import TISGateway

from .const import DOMAIN

DATA_BUS = f"{DOMAIN}_bus"


@dataclass(slots=True)
class _Lease:
    gateway: TISGateway
    users: int


def _leases(hass: HomeAssistant) -> dict[int, _Lease]:
    return hass.data.setdefault(DATA_BUS, {})


async def async_acquire(
    hass: HomeAssistant, host: str, port: int, factory: Callable[[str, int], TISGateway]
) -> TISGateway:
    """Return the connection for this port, opening it (with factory(host, port)) if none is open.

    Raises TISConnectionError when it cannot be opened.
    """
    leases = _leases(hass)
    lease = leases.get(port)
    if lease is None:
        gateway = factory(host, port)
        await gateway.connect()
        # Another entry may have opened the port while this one waited for connect().
        lease = leases.get(port)
        if lease is not None:
            await gateway.close()
        else:
            lease = leases[port] = _Lease(gateway, 0)
    lease.users += 1
    return lease.gateway


async def async_release(hass: HomeAssistant, gateway: TISGateway) -> None:
    """Give a connection back; close it when no entry uses it any more (or it was never shared)."""
    leases = _leases(hass)
    for port, lease in list(leases.items()):
        if lease.gateway is gateway:
            lease.users -= 1
            if lease.users <= 0:
                del leases[port]
                await gateway.close()
            return
    await gateway.close()
