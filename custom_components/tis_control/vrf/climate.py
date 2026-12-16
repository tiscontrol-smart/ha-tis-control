"""One climate entity per VRF indoor unit, offering only what the gateway says the system supports."""

from __future__ import annotations

import dataclasses
from typing import Any

from homeassistant.components.climate import (
    FAN_AUTO,
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
    SWING_ON,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    MAJOR_VERSION,
    MINOR_VERSION,
    PRECISION_WHOLE,
    UnitOfTemperature,
)

from .entity import VrfEntity
from .hub import UnitKey, VrfHub
from .model import (
    LOUVRE_POSITIONS,
    FanSpeed,
    Louvre,
    Mode,
    Power,
    SpecialFeatures,
    UnitCommand,
    louvre_fan_word,
)

MODE_TO_HA = {Mode.COOL: HVACMode.COOL, Mode.HEAT: HVACMode.HEAT, Mode.FAN: HVACMode.FAN_ONLY, Mode.DRY: HVACMode.DRY}
HA_TO_MODE = {v: k for k, v in MODE_TO_HA.items()}
FAN_TO_HA = {FanSpeed.AUTO: FAN_AUTO, FanSpeed.LOW: FAN_LOW, FanSpeed.MEDIUM: FAN_MEDIUM, FanSpeed.HIGH: FAN_HIGH}
HA_TO_FAN = {v: k for k, v in FAN_TO_HA.items()}
# A vane either swings (0) or stays at one of six positions.
POSITIONS = [f"position_{n}" for n in range(1, LOUVRE_POSITIONS + 1)]
SWING_OPTIONS = [SWING_ON, *POSITIONS]

NATIVE_UNITS = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 11)


def _vane_to_ha(value: int) -> str | None:
    if value == 0:
        return SWING_ON
    if 1 <= value <= LOUVRE_POSITIONS:
        return POSITIONS[value - 1]
    return None


def _vane_from_ha(option: str) -> int:
    return 0 if option == SWING_ON else POSITIONS.index(option) + 1


class VrfClimate(VrfEntity, ClimateEntity):
    """Power, mode, setpoint, fan and vanes of one indoor unit; room temperature as the current one."""

    _attr_name = None
    _attr_translation_key = "vrf_unit"
    _attr_precision = PRECISION_WHOLE
    _attr_target_temperature_step = 1

    def __init__(self, hub: VrfHub, entry_id: str, key: UnitKey) -> None:
        super().__init__(hub, entry_id, key)
        self._attr_unique_id = self._unit_id
        caps = self.capabilities
        self._attr_min_temp = caps.min_temp
        self._attr_max_temp = caps.max_temp
        self._attr_hvac_modes = [HVACMode.OFF, *(MODE_TO_HA[m] for m in caps.controllable_modes)]
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.TURN_ON | ClimateEntityFeature.TURN_OFF
        )
        fans = caps.controllable_fans
        if fans:
            features |= ClimateEntityFeature.FAN_MODE
            self._attr_fan_modes = [FAN_TO_HA[f] for f in fans]
        if caps.swing_up_down:
            features |= ClimateEntityFeature.SWING_MODE
            self._attr_swing_modes = SWING_OPTIONS
        if caps.swing_left_right:
            features |= ClimateEntityFeature.SWING_HORIZONTAL_MODE
            self._attr_swing_horizontal_modes = SWING_OPTIONS
        self._attr_supported_features = features

    @property
    def hvac_mode(self) -> HVACMode | None:
        if (status := self.unit_status) is None:
            return None
        if not status.power:
            return HVACMode.OFF
        mode = status.known_mode
        return MODE_TO_HA.get(mode) if mode is not None else None

    @property
    def fan_mode(self) -> str | None:
        if (status := self.unit_status) is None or (fan := status.known_fan) is None:
            return None
        return FAN_TO_HA[fan]

    @property
    def swing_mode(self) -> str | None:
        status = self.unit_status
        return None if status is None else _vane_to_ha(status.louvre.up_down)

    @property
    def swing_horizontal_mode(self) -> str | None:
        status = self.unit_status
        return None if status is None else _vane_to_ha(status.louvre.left_right)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if (status := self.unit_status) is None:
            return None
        attrs: dict[str, Any] = {"unit_address": str(self.key[1]), "gateway": self.key[0]}
        if status.known_mode is None:
            # A mode value the protocol document has no control value for (0x03, 0x05, 0x06...).
            attrs["mode_code"] = status.mode
        if SpecialFeatures.MASTER_SLAVE in self.capabilities.special:
            attrs["master_unit"] = status.master
        return attrs

    def _setpoint(self) -> float | None:
        status = self.unit_status
        return None if status is None else status.setpoint

    def _room(self) -> float | None:
        status = self.unit_status
        return None if status is None else status.room_temp

    # Home Assistant 2026.11 renamed these to native_*; the old names stop working in 2027.11.
    if NATIVE_UNITS:
        _attr_native_temperature_unit = UnitOfTemperature.CELSIUS

        @property
        def native_target_temperature(self) -> float | None:
            return self._setpoint()

        @property
        def native_current_temperature(self) -> float | None:
            return self._room()

    else:
        _attr_temperature_unit = UnitOfTemperature.CELSIUS

        @property
        def target_temperature(self) -> float | None:
            return self._setpoint()

        @property
        def current_temperature(self) -> float | None:
            return self._room()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self._async_send(UnitCommand(power=Power.OFF), power=False)
            return
        mode = HA_TO_MODE[hvac_mode]
        await self._async_send(UnitCommand(power=Power.ON, mode=mode), power=True, mode=int(mode))

    async def async_turn_on(self) -> None:
        await self._async_send(UnitCommand(power=Power.ON), power=True)

    async def async_turn_off(self) -> None:
        await self._async_send(UnitCommand(power=Power.OFF), power=False)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if (mode := kwargs.get("hvac_mode")) is not None:
            await self.async_set_hvac_mode(mode)
        if (temp := kwargs.get(ATTR_TEMPERATURE)) is None:
            return
        value = max(self.capabilities.min_temp, min(self.capabilities.max_temp, round(temp)))
        await self._async_send(UnitCommand(setpoint=value), setpoint=value)

    async def _async_set_louvre_fan(self, louvre: Louvre, fan: int) -> None:
        await self._async_send(UnitCommand(louvre_fan=louvre_fan_word(louvre, fan)), louvre=louvre, fan=fan)

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        status = self.unit_status
        louvre = status.louvre if status else Louvre()
        await self._async_set_louvre_fan(louvre, int(HA_TO_FAN[fan_mode]))

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        status = self.unit_status
        louvre = status.louvre if status else Louvre()
        fan = status.fan if status else int(FanSpeed.AUTO)
        await self._async_set_louvre_fan(dataclasses.replace(louvre, up_down=_vane_from_ha(swing_mode)), fan)

    async def async_set_swing_horizontal_mode(self, swing_horizontal_mode: str) -> None:
        status = self.unit_status
        louvre = status.louvre if status else Louvre()
        fan = status.fan if status else int(FanSpeed.AUTO)
        await self._async_set_louvre_fan(
            dataclasses.replace(louvre, left_right=_vane_from_ha(swing_horizontal_mode)), fan
        )
