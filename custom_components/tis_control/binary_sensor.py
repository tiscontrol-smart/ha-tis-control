"""Binary sensors: the fault flag of each VRF indoor unit."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TISAnyConfigEntry
from .vrf.hub import VrfHub
from .vrf.sensors import VrfFaultBinarySensor

# Entities read the hub's last poll; nothing is sent from here.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: TISAnyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    if isinstance(hub, VrfHub):
        async_add_entities(VrfFaultBinarySensor(hub, entry.entry_id, key) for key in hub.units)
