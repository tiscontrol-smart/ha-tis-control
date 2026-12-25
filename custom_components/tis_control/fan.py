"""TIS air purifier."""

from __future__ import annotations

from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.percentage import percentage_to_ranged_value, ranged_value_to_percentage

from . import TISConfigEntry, appliances
from .const import KIND_FAN
from .entity import TISMachineEntity

# Commands wait for the module's own confirmation, one at a time per module.
PARALLEL_UPDATES = 0

_SPEEDS = (1, appliances.PURIFIER_SPEEDS)


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(
        TISPurifier(hub, entry.entry_id, spec) for spec in hub.devices if spec["type"] == KIND_FAN
    )


class TISPurifier(TISMachineEntity, FanEntity):
    _attr_translation_key = "purifier"
    _attr_speed_count = appliances.PURIFIER_SPEEDS
    _attr_preset_modes = list(appliances.PURIFIER_MODES)
    _attr_supported_features = (
        FanEntityFeature.SET_SPEED
        | FanEntityFeature.PRESET_MODE
        | FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
    )

    @property
    def is_on(self) -> bool | None:
        return self.state_of("power")

    @property
    def percentage(self) -> int | None:
        """The manual speed; the other modes choose their own."""
        if self.is_on is False:
            return 0
        speed = self.state_of("fan")
        if speed is None or speed >= appliances.PURIFIER_SPEEDS:
            return None
        return ranged_value_to_percentage(_SPEEDS, speed + 1)

    @property
    def preset_mode(self) -> str | None:
        mode = self.state_of("mode")
        return appliances.PURIFIER_MODES[mode] if mode is not None and mode < len(appliances.PURIFIER_MODES) else None

    async def async_turn_on(
        self, percentage: int | None = None, preset_mode: str | None = None, **kwargs: Any
    ) -> None:
        await self._async_set({appliances.POWER: 1})
        if preset_mode is not None:
            await self.async_set_preset_mode(preset_mode)
        elif percentage:
            await self._async_set_speed(percentage)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set({appliances.POWER: 0})

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self._async_set({appliances.PURIFIER_MODE: appliances.PURIFIER_MODES.index(preset_mode)})

    async def async_set_percentage(self, percentage: int) -> None:
        if not percentage:
            await self.async_turn_off()
            return
        if not self.is_on:
            await self._async_set({appliances.POWER: 1})
        await self._async_set_speed(percentage)

    async def _async_set_speed(self, percentage: int) -> None:
        speed = max(1, round(percentage_to_ranged_value(_SPEEDS, percentage)))
        await self._async_set(
            {appliances.PURIFIER_MODE: appliances.PURIFIER_MANUAL, appliances.PURIFIER_FAN: speed - 1}
        )
