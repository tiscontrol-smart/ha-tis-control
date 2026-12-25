"""TIS relay channels that are not lights (sockets, pumps, valves), and on/off functions of air machines."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TISConfigEntry
from .const import KIND_OPTION, KIND_SWITCH
from .entity import TISChannelEntity, TISMachineEntity

# Commands are single UDP datagrams and state is pushed, so nothing needs throttling.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(
        TISSwitch(hub, entry.entry_id, spec) for spec in hub.devices if spec["type"] == KIND_SWITCH
    )
    async_add_entities(
        TISOption(hub, entry.entry_id, spec) for spec in hub.devices if spec["type"] == KIND_OPTION
    )


class TISSwitch(TISChannelEntity, SwitchEntity):
    @property
    def is_on(self) -> bool | None:
        level = self.level
        return None if level is None else level > 0

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set_level(100)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set_level(0)


class TISOption(TISMachineEntity, SwitchEntity):
    """One function of an air purifier or dehumidifier, such as its ioniser."""

    @property
    def is_on(self) -> bool | None:
        return self.state_of(self.spec["field"])

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._async_set({self.spec["function"]: 1})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._async_set({self.spec["function"]: 0})
