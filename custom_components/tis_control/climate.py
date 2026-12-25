"""TIS air-conditioning: HVAC modules through their status frame, wall panels through panel control."""

from __future__ import annotations

from typing import Any

from tis_smartbus import AcMode, FanSpeed, PanelType, TISConnectionError

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    FAN_AUTO,
    FAN_HIGH,
    FAN_LOW,
    FAN_MEDIUM,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import (
    ATTR_TEMPERATURE,
    MAJOR_VERSION,
    MINOR_VERSION,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TISAnyConfigEntry, hvac
from .const import DOMAIN, KIND_CLIMATE
from .entity import TISEntity
from .floor import TISFloorHeating
from .vrf.climate import VrfClimate
from .vrf.hub import VrfHub

# TIS commands are single UDP datagrams and state is pushed; VRF commands queue on their line's own lock.
PARALLEL_UPDATES = 0

MODE_TO_HA = {
    AcMode.COOL: HVACMode.COOL,
    AcMode.HEAT: HVACMode.HEAT,
    AcMode.FAN: HVACMode.FAN_ONLY,
    AcMode.AUTO: HVACMode.HEAT_COOL,
}
MODE_TO_ACTION = {AcMode.COOL: HVACAction.COOLING, AcMode.HEAT: HVACAction.HEATING, AcMode.FAN: HVACAction.FAN}
HA_TO_MODE = {v: k for k, v in MODE_TO_HA.items()}
FAN_TO_HA = {FanSpeed.AUTO: FAN_AUTO, FanSpeed.LOW: FAN_LOW, FanSpeed.MEDIUM: FAN_MEDIUM, FanSpeed.HIGH: FAN_HIGH}
HA_TO_FAN = {v: k for k, v in FAN_TO_HA.items()}

# Only thermostats have it; the library has no name for it.
MODE_DRY = 4

NATIVE_UNITS = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 11)


async def async_setup_entry(
    hass: HomeAssistant, entry: TISAnyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    if isinstance(hub, VrfHub):
        async_add_entities(VrfClimate(hub, entry.entry_id, key) for key in hub.units)
        return
    async_add_entities(
        (TISFloorHeating if "zone" in spec else TISClimate)(hub, entry.entry_id, spec)
        for spec in hub.devices
        if spec["type"] == KIND_CLIMATE
    )


class TISClimate(TISEntity, ClimateEntity):
    """An HVAC module, or a wall panel that controls an air conditioner.

    An HVAC module is read, confirms each command and reports its room temperature. A wall panel only
    broadcasts its changes, one field per telegram: until a field has been heard on the bus it shows as
    unknown, and every command we send updates the field we changed so the card stays in step.
    """

    _attr_hvac_modes = [HVACMode.OFF, *MODE_TO_HA.values()]
    _attr_fan_modes = list(FAN_TO_HA.values())
    _attr_target_temperature_step = 1
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.FAN_MODE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self._min_celsius = self.spec.get("minTemp", 16)
        self._max_celsius = self.spec.get("maxTemp", 30)
        self._thermostat: bool = self.address in self.hub.thermostats
        if self._thermostat:
            self._attr_hvac_modes = [*self._attr_hvac_modes, HVACMode.DRY]

    @property
    def _fahrenheit(self) -> bool:
        return self.hub.fahrenheit.get(self.address, False)

    @property
    def _unit(self) -> UnitOfTemperature:
        """The unit the module counts in; Home Assistant converts to the one the user reads."""
        return UnitOfTemperature.FAHRENHEIT if self._fahrenheit else UnitOfTemperature.CELSIUS

    def _limits(self) -> tuple[float, float]:
        """The usual limits, narrowed to what the module accepts: it ignores a setpoint outside its own."""
        low, high = self._min_celsius, self._max_celsius
        if self._fahrenheit:
            low, high = round(low * 9 / 5 + 32), round(high * 9 / 5 + 32)
        own = self.hub.hvac_limits.get(self.address, {}).get(self._setpoint_kind(self.hvac_mode))
        if own is None:
            return low, high
        both = max(low, own[0]), min(high, own[1])
        return both if both[0] < both[1] else own

    @property
    def min_temp(self) -> float:
        return self._limits()[0]

    @property
    def max_temp(self) -> float:
        return self._limits()[1]

    @property
    def _state(self) -> dict[PanelType, int]:
        return self.hub.panels[self.address]

    @property
    def hvac_mode(self) -> HVACMode | None:
        power = self._state.get(PanelType.AC_POWER)
        if power is None:
            return None
        if not power:
            return HVACMode.OFF
        if self._thermostat and self._state.get(PanelType.MODE) == MODE_DRY:
            return HVACMode.DRY
        try:
            return MODE_TO_HA[AcMode(self._state.get(PanelType.MODE, AcMode.COOL))]
        except ValueError:
            return HVACMode.COOL

    @property
    def hvac_action(self) -> HVACAction | None:
        """What an HVAC module calls for now, which depends on the room and not only on the mode.

        Unknown while Stand Alone is off: the outputs then follow the paired wall panel instead.
        """
        status = self.hub.hvac_status.get(self.address)
        if status is None or not self.hub.stand_alone.get(self.address):
            return None
        if not self._state.get(PanelType.AC_POWER):
            return HVACAction.OFF
        if status.demand is None:
            return None
        if not status.demand & 0x0F:  # no fan speed: nothing runs
            return HVACAction.IDLE
        return MODE_TO_ACTION.get(status.demand >> 4)

    @property
    def fan_mode(self) -> str | None:
        fan = self._state.get(PanelType.FAN_SPEED)
        try:
            return None if fan is None else FAN_TO_HA[FanSpeed(fan)]
        except ValueError:
            return None

    @property
    def _is_module(self) -> bool:
        return self.address in self.hub.hvac_modules

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Whether the module drives its outputs itself; without it they follow a paired wall panel."""
        if (stand_alone := self.hub.stand_alone.get(self.address)) is None:
            return None
        return {"stand_alone": stand_alone}

    def _setpoint_kind(self, mode: HVACMode | None) -> PanelType:
        if mode == HVACMode.HEAT:
            return PanelType.HEAT_SETPOINT
        if mode == HVACMode.HEAT_COOL and self._is_module:
            return PanelType.AUTO_SETPOINT
        return PanelType.COOL_SETPOINT

    def _setpoint(self) -> float | None:
        if self.hvac_mode == HVACMode.DRY:
            status = self.hub.hvac_status.get(self.address)
            return None if status is None else status.fourth
        return self._state.get(self._setpoint_kind(self.hvac_mode))

    def _room(self) -> float | None:
        status = self.hub.hvac_status.get(self.address)
        return None if status is None else hvac.room_temperature(status, self._fahrenheit)

    # Home Assistant 2026.11 renamed the unit and setpoint to native_*; the old names stop working in
    # 2027.11. Use whichever this Home Assistant has, so older installs keep working too.
    if NATIVE_UNITS:
        @property
        def native_temperature_unit(self) -> str:
            return self._unit

        @property
        def native_target_temperature(self) -> float | None:
            return self._setpoint()

        @property
        def native_current_temperature(self) -> float | None:
            return self._room()

    else:
        @property
        def temperature_unit(self) -> str:
            return self._unit

        @property
        def target_temperature(self) -> float | None:
            return self._setpoint()

        @property
        def current_temperature(self) -> float | None:
            return self._room()

    async def _async_send(self, changes: dict[PanelType, int], dry: int | None = None) -> None:
        if not self._is_module:
            for kind, value in changes.items():
                self._command(self.hub.gateway.panel, *self.address, kind, value)
                self._state[kind] = value
            self.async_write_ha_state()
            return
        try:
            confirmed = await self.hub.async_set_hvac(self.address, changes, dry)
        except TISConnectionError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="cannot_send") from err
        if not confirmed:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="no_confirmation",
                translation_placeholders={"module": f"{self.address[0]}.{self.address[1]}"},
            )

    @staticmethod
    def _mode_number(mode: HVACMode) -> int:
        return MODE_DRY if mode == HVACMode.DRY else HA_TO_MODE[mode]

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self._async_send({PanelType.AC_POWER: 0})
        else:
            await self._async_send({PanelType.AC_POWER: 1, PanelType.MODE: self._mode_number(hvac_mode)})

    async def async_turn_on(self) -> None:
        await self._async_send({PanelType.AC_POWER: 1})

    async def async_turn_off(self) -> None:
        await self._async_send({PanelType.AC_POWER: 0})

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self._async_send({PanelType.FAN_SPEED: HA_TO_FAN[fan_mode]})

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the temperature, and the mode too when the call carries one."""
        changes: dict[PanelType, int] = {}
        mode = self.hvac_mode
        if (wanted := kwargs.get(ATTR_HVAC_MODE)) is not None:
            mode = wanted
            changes[PanelType.AC_POWER] = int(wanted != HVACMode.OFF)
            if wanted != HVACMode.OFF:
                changes[PanelType.MODE] = self._mode_number(wanted)
        if (temp := kwargs.get(ATTR_TEMPERATURE)) is not None:
            if mode == HVACMode.DRY:
                await self._async_send(changes, round(temp))
                return
            changes[self._setpoint_kind(mode)] = round(temp)
        if changes:
            await self._async_send(changes)
