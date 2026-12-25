"""Areas of a TIS security module or gateway, as alarm panels.

The state is the area's arming mode. That an alarm is going off is not shown: how the modules report it has
not been seen on a real one, and an alarm panel that stays quiet by mistake is worse than none.
"""

from __future__ import annotations

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TISConfigEntry, security
from .const import KIND_ALARM
from .entity import TISMachineEntity

# Commands wait for the module's own confirmation, one at a time per module.
PARALLEL_UPDATES = 0

_STATES = {
    security.VACATION: AlarmControlPanelState.ARMED_VACATION,
    security.AWAY: AlarmControlPanelState.ARMED_AWAY,
    security.NIGHT: AlarmControlPanelState.ARMED_NIGHT,
    security.NIGHT_WITH_GUEST: AlarmControlPanelState.ARMED_NIGHT,
    security.DAY: AlarmControlPanelState.ARMED_HOME,
    security.DISARMED: AlarmControlPanelState.DISARMED,
}


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(
        TISAlarmArea(hub, entry.entry_id, spec) for spec in hub.devices if spec["type"] == KIND_ALARM
    )


class TISAlarmArea(TISMachineEntity, AlarmControlPanelEntity):
    _attr_code_arm_required = False
    _attr_supported_features = (
        AlarmControlPanelEntityFeature.ARM_AWAY
        | AlarmControlPanelEntityFeature.ARM_HOME
        | AlarmControlPanelEntityFeature.ARM_NIGHT
        | AlarmControlPanelEntityFeature.ARM_VACATION
    )

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Many gateways and areas are never used for security, so only the likely one starts enabled."""
        return self.spec["enabled"]

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        return _STATES.get(self.state_of(self.spec["field"]))

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        await self._async_mode(security.DISARMED)

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        await self._async_mode(security.AWAY)

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        await self._async_mode(security.DAY)

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        await self._async_mode(security.NIGHT)

    async def async_alarm_arm_vacation(self, code: str | None = None) -> None:
        await self._async_mode(security.VACATION)

    async def _async_mode(self, mode: int) -> None:
        wanted = bytes([self.spec["area"], mode])
        await self._async_confirmed(
            security.SET, wanted + b"\0\0", security.SET_REPLY, lambda c: c[:2] == wanted, self.spec["read"]
        )
