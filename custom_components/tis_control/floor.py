"""Floor heating: one climate entity per zone of a thermostat or valve controller."""

from __future__ import annotations

from typing import Any

from tis_smartbus import OpCode

from homeassistant.components.climate import ATTR_HVAC_MODE, ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.const import ATTR_TEMPERATURE, MAJOR_VERSION, MINOR_VERSION, UnitOfTemperature

from . import appliances
from .entity import TISEntity


class TISFloorHeating(TISEntity, ClimateEntity):
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT]
    _attr_target_temperature_step = 1
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.zone: int = self.spec["zone"]
        self._attr_min_temp = self.spec["minTemp"]
        self._attr_max_temp = self.spec["maxTemp"]

    def _field(self, name: str) -> Any:
        return self.hub.sensors.get((*self.address, f"floor_{self.zone}_{name}"))

    @property
    def available(self) -> bool:
        return self.hub.sensor_online(self.address, self.spec["read"])

    @property
    def _unit(self) -> UnitOfTemperature:
        return UnitOfTemperature.FAHRENHEIT if self._field("fahrenheit") else UnitOfTemperature.CELSIUS

    @property
    def hvac_mode(self) -> HVACMode | None:
        power = self._field("power")
        return None if power is None else HVACMode.HEAT if power else HVACMode.OFF

    # See climate.py: the names changed in Home Assistant 2026.11.
    if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 11):
        @property
        def native_temperature_unit(self) -> str:
            return self._unit

        @property
        def native_target_temperature(self) -> float | None:
            return self._field("target")

        @property
        def native_current_temperature(self) -> float | None:
            return self._field("room")

    else:
        @property
        def temperature_unit(self) -> str:
            return self._unit

        @property
        def target_temperature(self) -> float | None:
            return self._field("target")

        @property
        def current_temperature(self) -> float | None:
            return self._field("room")

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        await self._async_send(appliances.floor_power(self.zone, hvac_mode != HVACMode.OFF))

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if (mode := kwargs.get(ATTR_HVAC_MODE)) is not None:
            await self.async_set_hvac_mode(mode)
        if (degrees := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self._async_send(appliances.floor_target(self.zone, round(degrees)))

    async def _async_send(self, content: bytes) -> None:
        await self._async_confirmed(
            OpCode.PANEL_CONTROL, content, OpCode.PANEL_CONTROL_REPLY, lambda _: True, self.spec["read"]
        )
