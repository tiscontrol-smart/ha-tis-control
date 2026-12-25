"""Sensors: climate, air quality, weather and energy on the TIS bus, and each VRF unit's fault code."""

from __future__ import annotations

import re
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import (
    CONCENTRATION_MICROGRAMS_PER_CUBIC_METER,
    DEGREE,
    LIGHT_LUX,
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfSpeed,
    UnitOfTemperature,
)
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


# Field -> device class and unit. Fields without one (the 1-5 air-quality levels) show the bare number.
KINDS: dict[str, tuple[SensorDeviceClass | None, str | None]] = {
    "temperature": (SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
    "setpoint": (SensorDeviceClass.TEMPERATURE, UnitOfTemperature.CELSIUS),
    "battery": (SensorDeviceClass.BATTERY, PERCENTAGE),
    "battery_voltage": (SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT),
    "humidity": (SensorDeviceClass.HUMIDITY, PERCENTAGE),
    "illuminance": (SensorDeviceClass.ILLUMINANCE, LIGHT_LUX),
    "pm25": (SensorDeviceClass.PM25, CONCENTRATION_MICROGRAMS_PER_CUBIC_METER),
    "filter_life": (None, PERCENTAGE),
    "voltage": (SensorDeviceClass.VOLTAGE, UnitOfElectricPotential.VOLT),
    "current": (SensorDeviceClass.CURRENT, UnitOfElectricCurrent.AMPERE),
    "power": (SensorDeviceClass.POWER, UnitOfPower.WATT),
    "energy": (SensorDeviceClass.ENERGY, UnitOfEnergy.KILO_WATT_HOUR),
    "wind_direction": (SensorDeviceClass.WIND_DIRECTION, DEGREE),
    "wind_speed": (SensorDeviceClass.WIND_SPEED, None),
}
_NUMBERED = re.compile(r"^zb\d+_|_\d+$")
STATE_CLASSES = {
    "energy": SensorStateClass.TOTAL_INCREASING,
    "wind_direction": SensorStateClass.MEASUREMENT_ANGLE,
}
# The weather station sends its wind speed in the unit chosen on it.
WIND_UNITS = {
    1: UnitOfSpeed.METERS_PER_SECOND,
    2: UnitOfSpeed.KILOMETERS_PER_HOUR,
    3: UnitOfSpeed.MILES_PER_HOUR,
}


class TISSensor(TISSensorEntity, SensorEntity):
    def __init__(self, hub: TISHub, entry_id: str, spec: dict[str, Any]) -> None:
        super().__init__(hub, entry_id, spec)
        kind = _NUMBERED.sub("", self.field)  # one of several alike on the same module
        self._attr_device_class, self._unit = KINDS.get(kind, (None, None))
        self._attr_state_class = STATE_CLASSES.get(kind, SensorStateClass.MEASUREMENT)

    @property
    def native_unit_of_measurement(self) -> str | None:
        if self.field == "wind_speed":
            return WIND_UNITS.get(self.hub.sensors.get((*self.address, "wind_unit"), 0))
        return self._unit

    @property
    def native_value(self) -> int | float | None:
        if self.field == "wind_speed" and self.native_unit_of_measurement is None:
            return None  # a number without its unit would be misread
        return self.value
