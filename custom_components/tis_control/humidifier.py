"""TIS air dehumidifier."""

from __future__ import annotations

from typing import Any

from homeassistant.components.humidifier import (
    HumidifierDeviceClass,
    HumidifierEntity,
    HumidifierEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TISConfigEntry, appliances
from .const import KIND_HUMIDIFIER
from .entity import TISMachineEntity

# Commands wait for the module's own confirmation, one at a time per module.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(
        TISDehumidifier(hub, entry.entry_id, spec) for spec in hub.devices if spec["type"] == KIND_HUMIDIFIER
    )


class TISDehumidifier(TISMachineEntity, HumidifierEntity):
    _attr_translation_key = "dehumidifier"
    _attr_device_class = HumidifierDeviceClass.DEHUMIDIFIER
    _attr_supported_features = HumidifierEntityFeature.MODES
    _attr_available_modes = list(appliances.DRY_MODES)
    _attr_min_humidity = appliances.DRY_TARGETS[0]
    _attr_max_humidity = appliances.DRY_TARGETS[-1]

    @property
    def is_on(self) -> bool | None:
        return self.state_of("power")

    @property
    def current_humidity(self) -> int | None:
        return self.state_of("humidity")

    @property
    def target_humidity(self) -> int | None:
        step = self.state_of("target_humidity")
        return appliances.DRY_TARGETS[step] if step is not None and step < len(appliances.DRY_TARGETS) else None

    @property
    def mode(self) -> str | None:
        mode = self.state_of("mode")
        return appliances.DRY_MODES[mode] if mode is not None and mode < len(appliances.DRY_MODES) else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set({appliances.POWER: 1})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set({appliances.POWER: 0})

    async def async_set_humidity(self, humidity: int) -> None:
        """The machine only knows a few targets; take the nearest."""
        targets = appliances.DRY_TARGETS
        nearest = min(range(len(targets)), key=lambda step: abs(targets[step] - humidity))
        await self._async_set({appliances.DRY_HUMIDITY: nearest})

    async def async_set_mode(self, mode: str) -> None:
        await self._async_set({appliances.DRY_MODE: appliances.DRY_MODES.index(mode)})
