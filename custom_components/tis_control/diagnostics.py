"""Diagnostics download for TIS Control."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import TISAnyConfigEntry
from .vrf.hub import VrfHub


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: TISAnyConfigEntry) -> dict[str, Any]:
    hub = entry.runtime_data
    if isinstance(hub, VrfHub):
        return _vrf_diagnostics(entry, hub)
    return {
        "gateway": {"host": entry.data["host"], "port": entry.data["port"], "local_ip": hub.gateway.local_ip},
        "devices": entry.data["devices"],
        "online": {f"{s}.{d}": ok for (s, d), ok in hub.online.items()},
        "channels": {f"{s}.{d}.{c}": lvl for (s, d, c), lvl in hub.channels.items()},
        "sensors": {f"{s}.{d}.{field}": value for (s, d, field), value in hub.sensors.items()},
        "hvac_stand_alone": {f"{s}.{d}": on for (s, d), on in hub.stand_alone.items()},
        "hvac_fahrenheit": {f"{s}.{d}": on for (s, d), on in hub.fahrenheit.items()},
        "hvac_limits": {
            f"{s}.{d}": {k.name: pair for k, pair in limits.items()} for (s, d), limits in hub.hvac_limits.items()
        },
        "panels": {f"{s}.{d}": {k.name: v for k, v in st.items()} for (s, d), st in hub.panels.items()},
    }


def _vrf_diagnostics(entry: TISAnyConfigEntry, hub: VrfHub) -> dict[str, Any]:
    transport = hub.transport
    return {
        "line": transport.name,
        "entry": dict(entry.data),
        "capabilities": {
            gateway: {**caps.as_dict(), "brand_name": caps.brand_name} for gateway, caps in hub.capabilities.items()
        },
        "poll_cycles": hub.cycles,
        "requests": getattr(transport, "requests", None),
        "lost_replies": getattr(transport, "lost_replies", None),
        "units": {
            f"{gateway}/{unit}": {
                "online": hub.online.get((gateway, unit)),
                "raw": list(status.raw) if (status := hub.status.get((gateway, unit))) else None,
            }
            for gateway, unit in hub.units
        },
    }
