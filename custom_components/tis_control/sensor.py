"""Sensors: temperature, humidity and light level on the TIS bus, and each VRF unit's fault code."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import LIGHT_LUX, PERCENTAGE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TISAnyConfigEntry
from .const import KIND_SENSOR
from .entity import TISSensorEntity
from .hub import TISHub
from .vrf.hub import VrfHub
from .vrf.sensors import VrfFaultCodeSensor

# Entities read the hub's last poll; nothing is sent from here.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: TISAnyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    if isinstance(hub, VrfHub):
        async_add_entities(VrfFaultCodeSensor(hub, entry.entry_id, key) for key in hub.units)
        return
    async_add_entities(
        TISSensor(hub, entry.entry_id, spec) for spec in hub.devices if spec["type"] == KIND_SENSOR
    )


UNITS = {
    "temperature": UnitOfTemperature.CELSIUS,
    "humidity": PERCENTAGE,
    "illuminance": LIGHT_LUX,
}


class TISSensor(TISSensorEntity, SensorEntity):
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hub: TISHub, entry_id: str, spec: dict[str, Any]) -> None:
        super().__init__(hub, entry_id, spec)
        self._attr_device_class = SensorDeviceClass(self.field)
        self._attr_native_unit_of_measurement = UNITS[self.field]

    @property
    def native_value(self) -> int | float | None:
        return self.value
