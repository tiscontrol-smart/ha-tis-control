"""Binary sensors: dry contacts, motion, occupancy and a full water tank, and each VRF unit's fault flag."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TISAnyConfigEntry
from .const import KIND_BINARY_SENSOR
from .entity import TISSensorEntity
from .hub import TISHub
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
        return
    async_add_entities(
        TISBinarySensor(hub, entry.entry_id, spec) for spec in hub.devices if spec["type"] == KIND_BINARY_SENSOR
    )


class TISBinarySensor(TISSensorEntity, BinarySensorEntity):
    """Motion, occupancy, or a dry contact, which is on when active.

    A contact is active when closed, or when open if its module has it set as normally closed.
    """

    def __init__(self, hub: TISHub, entry_id: str, spec: dict[str, Any]) -> None:
        super().__init__(hub, entry_id, spec)
        if self.field in ("motion", "occupancy"):
            self._attr_device_class = BinarySensorDeviceClass(self.field)
        elif self.field == "tank_full":
            self._attr_device_class = BinarySensorDeviceClass.PROBLEM

    @property
    def _normally_closed(self) -> bool:
        return bool(self.hub.sensors.get((*self.address, f"{self.field}_nc")))

    @property
    def is_on(self) -> bool | None:
        value = self.value
        return None if value is None else bool(value) != self._normally_closed

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self.field.startswith("input_") or self.value is None:
            return None
        return {"contact": "closed" if self.value else "open", "normally_closed": self._normally_closed}
