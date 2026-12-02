"""TIS dimmer and relay channels as lights."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.color import brightness_to_value, value_to_brightness

from . import TISConfigEntry
from .const import KIND_LIGHT
from .entity import TISChannelEntity

# Commands are single UDP datagrams and state is pushed, so nothing needs throttling.
PARALLEL_UPDATES = 0

LEVEL_SCALE = (1, 100)


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(
        TISLight(hub, entry.entry_id, spec) for spec in hub.devices if spec["type"] == KIND_LIGHT
    )


class TISLight(TISChannelEntity, LightEntity):
    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        if self.spec.get("dimmable"):
            self._attr_color_mode = ColorMode.BRIGHTNESS
            self._attr_supported_features = LightEntityFeature.TRANSITION
        else:
            self._attr_color_mode = ColorMode.ONOFF
        self._attr_supported_color_modes = {self._attr_color_mode}

    @property
    def _dimmable(self) -> bool:
        return self._attr_color_mode is ColorMode.BRIGHTNESS

    @property
    def is_on(self) -> bool | None:
        level = self.level
        return None if level is None else level > 0

    @property
    def brightness(self) -> int | None:
        level = self.level
        if level is None or not self._dimmable:
            return None
        return value_to_brightness(LEVEL_SCALE, level) if level else 0

    async def async_turn_on(self, **kwargs: Any) -> None:
        if not self._dimmable:
            level = 100
        elif ATTR_BRIGHTNESS in kwargs:
            level = max(1, round(brightness_to_value(LEVEL_SCALE, kwargs[ATTR_BRIGHTNESS])))
        elif (current := self.level) and current > 0:
            level = current
        else:
            level = self.hub.last_on.get((*self.address, self.channel), 100)
        await self._async_set_level(level, kwargs.get(ATTR_TRANSITION))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set_level(0, kwargs.get(ATTR_TRANSITION))
