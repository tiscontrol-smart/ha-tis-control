"""TIS curtains: curtain channels, two relays that drive one, and motors on the bus."""

from __future__ import annotations

from typing import Any

from tis_smartbus import CurtainAction, TISConnectionError

from homeassistant.components.cover import ATTR_POSITION, CoverDeviceClass, CoverEntity, CoverEntityFeature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import TISConfigEntry, appliances, zigbee
from .const import DOMAIN, KIND_COVER
from .entity import TISEntity, TISZigbeeEntity

# Commands are single UDP datagrams and state is pushed, so nothing needs throttling.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: TISConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(
        _kind(spec)(hub, entry.entry_id, spec) for spec in hub.devices if spec["type"] == KIND_COVER
    )


def _kind(spec: dict[str, Any]) -> type[TISCover | TISZigbeeCover]:
    if "zigbee" in spec:
        return TISZigbeeCover
    if "open" in spec:
        return TISRelayCover
    return TISMotor if spec.get("motor") else TISCover


class TISCover(TISEntity, CoverEntity):
    """Open / close / stop. Position feedback has no confirmed byte layout yet, so state is assumed."""

    _attr_assumed_state = True
    _attr_device_class = CoverDeviceClass.CURTAIN
    _attr_supported_features = (
        CoverEntityFeature.OPEN | CoverEntityFeature.CLOSE | CoverEntityFeature.STOP
    )
    _attr_is_closed: bool | None = None

    async def async_open_cover(self, **kwargs: Any) -> None:
        self._send(CurtainAction.OPEN, closed=False)

    async def async_close_cover(self, **kwargs: Any) -> None:
        self._send(CurtainAction.CLOSE, closed=True)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        self._send(CurtainAction.STOP, closed=self._attr_is_closed)

    def _send(self, action: CurtainAction, closed: bool | None) -> None:
        self._command(self.hub.gateway.curtain, *self.address, self.spec["channel"], action)
        self._attr_is_closed = closed
        self.async_write_ha_state()


class TISRelayCover(TISCover):
    """A curtain on two relays of one module: one opens it, the other closes it.

    The relay in the other direction is always switched off, and confirmed off, before one is switched on.
    """

    def _level(self, direction: str) -> int | None:
        return self.hub.channels.get((*self.address, self.spec[direction]))

    @property
    def available(self) -> bool:
        return super().available and self._level("open") is not None and self._level("close") is not None

    @property
    def is_opening(self) -> bool:
        return bool(self._level("open"))

    @property
    def is_closing(self) -> bool:
        return bool(self._level("close"))

    @callback
    def async_write_ha_state(self) -> None:
        """Whoever moves the curtain, the relay that is on tells where it will end up."""
        if self.is_opening != self.is_closing:
            self._attr_is_closed = self.is_closing
        super().async_write_ha_state()

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self._async_switch("close", 0)
        await self._async_switch("open", 100)

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self._async_switch("open", 0)
        await self._async_switch("close", 100)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        await self._async_switch("open", 0)
        await self._async_switch("close", 0)
        self._attr_is_closed = None  # somewhere on its way
        self.async_write_ha_state()

    async def _async_switch(self, direction: str, level: int) -> None:
        await self._async_set_channel(self.spec[direction], level)

    async def _async_set_channel(self, channel: int, level: int) -> None:
        key = (*self.address, channel)
        try:
            confirmed = await self.hub.async_set_channel(key, level)
        except TISConnectionError as err:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="cannot_send") from err
        if not confirmed:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="no_confirmation",
                translation_placeholders={"module": f"{self.address[0]}.{self.address[1]}"},
            )
        self.hub.set_level(key, level)
        self.async_write_ha_state()


class TISMotor(TISRelayCover):
    """A curtain or roller motor, or a projector lift, with its own bus address."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        if self.spec.get("position"):
            self._attr_assumed_state = False
            self._attr_supported_features = self.supported_features | CoverEntityFeature.SET_POSITION

    @property
    def available(self) -> bool:
        return self.hub.is_online(self.address)

    is_opening = None
    is_closing = None

    @property
    def current_cover_position(self) -> int | None:
        if not self.spec.get("position"):
            return None
        return self.hub.channels.get((*self.address, self.spec["channel"]))

    @property
    def is_closed(self) -> bool | None:
        position = self.current_cover_position
        return self._attr_is_closed if position is None else position == 0

    async def async_open_cover(self, **kwargs: Any) -> None:
        self._move(appliances.MOTOR_OPEN, closed=False)

    async def async_close_cover(self, **kwargs: Any) -> None:
        self._move(appliances.MOTOR_CLOSE, closed=True)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        self._move(appliances.MOTOR_STOP, closed=None)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        await self._async_set_channel(self.spec["channel"], kwargs[ATTR_POSITION])

    def _move(self, content: bytes, closed: bool | None) -> None:
        self._command(self.hub.gateway.send, appliances.MOTOR, *self.address, content)
        self._attr_is_closed = closed
        self.async_write_ha_state()


class TISZigbeeCover(TISZigbeeEntity, CoverEntity):
    """A curtain motor paired with a TIS Zigbee gateway."""

    _attr_device_class = CoverDeviceClass.CURTAIN
    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )

    @property
    def current_cover_position(self) -> int | None:
        return self.zigbee("position")

    @property
    def is_closed(self) -> bool | None:
        position = self.current_cover_position
        return None if position is None else position == 0

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self._async_move(zigbee.OPEN)

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self._async_move(zigbee.CLOSE)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        await self._async_move(zigbee.STOP)

    async def _async_move(self, action: int) -> None:
        await self._async_send(zigbee.MOVE, bytes([action, 0, 0, 0]), zigbee.MOVE_REPLY, zigbee.move_accepted)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        content = bytes([kwargs[ATTR_POSITION], 0, 0])
        await self._async_send(zigbee.POSITION, content, zigbee.POSITION_REPLY, zigbee.position_accepted)
