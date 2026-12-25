"""Base entity for TIS Control."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tis_smartbus import TISConnectionError

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from . import appliances
from .const import DOMAIN
from .hub import TISHub


class TISEntity(Entity):
    """One output (channel, curtain, AC, scene) on one TIS module."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: TISHub, entry_id: str, spec: dict[str, Any]) -> None:
        self.hub = hub
        self.spec = spec
        self.address: tuple[int, int] = (spec["subnet"], spec["device"])
        self._attr_unique_id = f"{entry_id}_{spec['id']}"
        self._attr_name = spec.get("name") or None
        module = spec.get("module") or f"TIS {self.address[0]}.{self.address[1]}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_{self.address[0]}_{self.address[1]}")},
            name=module,
            manufacturer="TIS Control",
            model=spec.get("model"),
        )

    @property
    def available(self) -> bool:
        return self.hub.is_online(self.address)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.hub.subscribe(self.address, self.async_write_ha_state))

    async def _async_confirmed(
        self, opcode: int, content: bytes, reply: int, accepted: Callable[[bytes], bool], read: str | None
    ) -> None:
        """Send a command that the module confirms, then read its new state unless the caller knows it."""
        try:
            confirmed = await self.hub.async_command(self.address, opcode, content, reply, accepted, read)
        except TISConnectionError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="cannot_send") from err
        if not confirmed:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="no_confirmation",
                translation_placeholders={"module": f"{self.address[0]}.{self.address[1]}"},
            )

    def _command(self, send: Callable[..., None], *args: Any) -> None:
        """Send one telegram, turning a closed bus connection into an error the user sees."""
        try:
            send(*args)
        except TISConnectionError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="cannot_send") from err


class TISSensorEntity(TISEntity):
    """One value read from a sensor or input module."""

    def __init__(self, hub: TISHub, entry_id: str, spec: dict[str, Any]) -> None:
        super().__init__(hub, entry_id, spec)
        self.field: str = spec["field"]

    @property
    def value(self) -> int | float | bool | None:
        """The last value heard; None until then (a light level only comes with the first motion)."""
        return self.hub.sensors.get((*self.address, self.field))

    @property
    def available(self) -> bool:
        return self.hub.sensor_online(self.address, self.spec["read"])


class TISMachineEntity(TISEntity):
    """Something whose whole state comes with one named read, such as an air purifier."""

    @property
    def available(self) -> bool:
        return self.hub.sensor_online(self.address, self.spec["read"])

    def state_of(self, field: str) -> Any:
        return self.hub.sensors.get((*self.address, field))

    async def _async_set(self, functions: dict[int, int]) -> None:
        for function, value in functions.items():
            await self._async_confirmed(
                appliances.OPTION,
                appliances.machine_command(function, value),
                appliances.OPTION_REPLY,
                appliances.machine_accepted,
                self.spec["read"],
            )


class TISZigbeeEntity(TISMachineEntity):
    """A light or curtain behind a Zigbee gateway, whose state is ``zb<record>_<what>``."""

    def zigbee(self, what: str) -> Any:
        return self.state_of(f"zb{self.spec['zigbee']}_{what}")

    async def _async_send(
        self, opcode: int, content: bytes, reply: int, accepted: Callable[[int, bytes], bool], **expected: Any
    ) -> None:
        """Send a command and show what it asked for. The gateway reports the real state a moment later."""
        number = self.spec["channel"]
        await self._async_confirmed(
            opcode, bytes([number]) + content, reply, lambda answer: accepted(number, answer), None
        )
        self.hub.set_fields(self.address, {f"zb{self.spec['zigbee']}_{k}": v for k, v in expected.items()})


class TISChannelEntity(TISEntity):
    """An output channel whose level is read back from the module."""

    def __init__(self, hub: TISHub, entry_id: str, spec: dict[str, Any]) -> None:
        super().__init__(hub, entry_id, spec)
        self.channel: int = spec["channel"]

    @property
    def level(self) -> int | None:
        """Return the channel level, 0-100, or None until it has been heard."""
        return self.hub.channels.get((*self.address, self.channel))

    @property
    def available(self) -> bool:
        """Return if the module answers and this channel's level is known."""
        return super().available and self.level is not None

    async def _async_set_level(self, level: int, transition: float | None = None) -> None:
        key = (*self.address, self.channel)
        try:
            confirmed = await self.hub.async_set_channel(key, level, round(transition or 0))
        except TISConnectionError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="cannot_send") from err
        if not confirmed:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="no_confirmation",
                translation_placeholders={"module": f"{self.address[0]}.{self.address[1]}"},
            )
        # The confirmation already updated the level; a fade reports where it is, so show the target.
        self.hub.set_level(key, level)
        self.async_write_ha_state()
