"""TIS air purifier, and fan outputs with three speeds."""

from __future__ import annotations

from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.percentage import (
    ordered_list_item_to_percentage,
    percentage_to_ordered_list_item,
    percentage_to_ranged_value,
    ranged_value_to_percentage,
)

from . import TISConfigEntry, appliances
from .const import KIND_FAN
from .entity import TISChannelEntity, TISMachineEntity

# Commands wait for the module's own confirmation, one at a time per module.
PARALLEL_UPDATES = 0

_SPEEDS = (1, appliances.PURIFIER_SPEEDS)
# A fan output is a channel that runs at one of these levels.
_LEVELS = [30, 60, 100]


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(
        (TISFan if "channel" in spec else TISPurifier)(hub, entry.entry_id, spec)
        for spec in hub.devices
        if spec["type"] == KIND_FAN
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


class TISFan(TISChannelEntity, FanEntity):
    """A fan on a fan output of a panel or of the fan module: low, medium or high."""

    _attr_speed_count = len(_LEVELS)
    _attr_supported_features = (
        FanEntityFeature.SET_SPEED | FanEntityFeature.TURN_ON | FanEntityFeature.TURN_OFF
    )

    @property
    def available(self) -> bool:
        """A panel may leave its fan out of the channel read, and then only says its level when it changes."""
        return self.hub.is_online(self.address)

    @property
    def percentage(self) -> int | None:
        if (level := self.level) is None:
            return None
        if level == 0:
            return 0
        speed = next((step for step in _LEVELS if level <= step), _LEVELS[-1])
        return ordered_list_item_to_percentage(_LEVELS, speed)

    @property
    def is_on(self) -> bool | None:
        return None if self.level is None else self.level > 0

    async def async_turn_on(
        self, percentage: int | None = None, preset_mode: str | None = None, **kwargs: Any
    ) -> None:
        if percentage is not None:
            await self.async_set_percentage(percentage)
            return
        await self._async_set_level(self.hub.last_on.get((*self.address, self.channel), _LEVELS[1]))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set_level(0)

    async def async_set_percentage(self, percentage: int) -> None:
        await self._async_set_level(percentage_to_ordered_list_item(_LEVELS, percentage) if percentage else 0)
