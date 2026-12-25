"""TIS dimmer and relay channels as lights."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_HS_COLOR,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.color import brightness_to_value, value_to_brightness

from . import TISConfigEntry, zigbee
from .const import KIND_LIGHT
from .entity import TISChannelEntity, TISZigbeeEntity

# Commands are single UDP datagrams and state is pushed, so nothing needs throttling.
PARALLEL_UPDATES = 0

LEVEL_SCALE = (1, 100)


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(
        (TISZigbeeLight if "zigbee" in spec else TISLight)(hub, entry.entry_id, spec)
        for spec in hub.devices
        if spec["type"] == KIND_LIGHT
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


_COLOR_MODES = {
    zigbee.DIMMABLE: ColorMode.BRIGHTNESS,
    zigbee.COLOUR: ColorMode.HS,
    zigbee.TEMPERATURE: ColorMode.COLOR_TEMP,
}


class TISZigbeeLight(TISZigbeeEntity, LightEntity):
    """A light paired with a TIS Zigbee gateway."""

    _attr_min_color_temp_kelvin = zigbee.WARMEST
    _attr_max_color_temp_kelvin = zigbee.COLDEST

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self._attr_color_mode = _COLOR_MODES.get(self.spec["light"], ColorMode.ONOFF)
        self._attr_supported_color_modes = {self._attr_color_mode}
        self._last_level = 100

    @property
    def available(self) -> bool:
        return super().available and bool(self.zigbee("online"))

    @property
    def is_on(self) -> bool | None:
        level = self.zigbee("level")
        return None if level is None else level > 0

    @property
    def brightness(self) -> int | None:
        level = self.zigbee("level")
        if level is None or self.color_mode is ColorMode.ONOFF:
            return None
        return value_to_brightness(LEVEL_SCALE, level) if level else 0

    @property
    def hs_color(self) -> tuple[float, float] | None:
        hue, saturation = self.zigbee("hue"), self.zigbee("saturation")
        if self.color_mode is not ColorMode.HS or hue is None or saturation is None:
            return None
        scale = zigbee.COLOUR_SCALE
        return min(hue, scale) * 360 / scale, min(saturation, scale) * 100 / scale

    @property
    def color_temp_kelvin(self) -> int | None:
        warmth = self.zigbee("hue")
        if self.color_mode is not ColorMode.COLOR_TEMP or warmth is None:
            return None
        return round(zigbee.COLDEST - min(warmth, 100) * (zigbee.COLDEST - zigbee.WARMEST) / 100)

    async def async_turn_on(self, **kwargs: Any) -> None:
        if ATTR_BRIGHTNESS in kwargs:
            level = max(1, round(brightness_to_value(LEVEL_SCALE, kwargs[ATTR_BRIGHTNESS])))
        else:
            level = self.zigbee("level") or self._last_level
        hue, saturation = self.zigbee("hue") or 0, self.zigbee("saturation") or 0
        if ATTR_HS_COLOR in kwargs:
            hue = round(kwargs[ATTR_HS_COLOR][0] * zigbee.COLOUR_SCALE / 360)
            saturation = round(kwargs[ATTR_HS_COLOR][1] * zigbee.COLOUR_SCALE / 100)
        elif ATTR_COLOR_TEMP_KELVIN in kwargs:
            span = zigbee.COLDEST - zigbee.WARMEST
            hue = min(100, max(0, round((zigbee.COLDEST - kwargs[ATTR_COLOR_TEMP_KELVIN]) * 100 / span)))
        await self._async_light(level, hue, saturation)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._last_level = self.zigbee("level") or self._last_level
        await self._async_light(0, self.zigbee("hue") or 0, self.zigbee("saturation") or 0)

    async def _async_light(self, level: int, hue: int, saturation: int) -> None:
        colour = [saturation] if self.color_mode is ColorMode.HS else []
        await self._async_send(
            zigbee.LIGHT, bytes([level, hue, 0, *colour]), zigbee.LIGHT_REPLY, zigbee.light_accepted,
            level=level, hue=hue, saturation=saturation,
        )
