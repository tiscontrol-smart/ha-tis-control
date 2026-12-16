"""Live state of the VRF indoor units on one line, shared by their entities."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
import dataclasses
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from .model import Capabilities, UnitAddress, UnitCommand, UnitStatus
from .transport import VrfConnectionError, VrfError, VrfNoReply, VrfTransport

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

# Wall controllers change units too, so their state is read back regularly. A full line (4 gateways of
# 32 units) is 8 reads and about 1.9 s of line time at 9600 baud 8E1: 19 % of the line.
POLL_INTERVAL = timedelta(seconds=10)
# A unit that answered before only counts as gone after this many cycles in a row without an answer.
MISSES_BEFORE_UNAVAILABLE = 2
# The gateway passes a command on to the VRF's own bus, so the status words can still show the old value
# for a while. What was just set is shown until the unit reports it, or until this runs out.
HOLD_SECONDS = 20.0

UnitKey = tuple[int, UnitAddress]  # (gateway, unit)
# Fields a command sets, in UnitStatus terms.
HELD_FIELDS = ("power", "setpoint", "mode", "fan", "louvre")


@dataclasses.dataclass(slots=True)
class GatewayConfig:
    gateway: int
    units: list[UnitAddress]
    capabilities: Capabilities | None = None


class VrfHub:
    """Polls every unit, remembers what it reported and tells entities when it changes."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        transport: VrfTransport,
        gateways: list[GatewayConfig],
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.transport = transport
        self.gateways = gateways
        self.capabilities: dict[int, Capabilities] = {
            g.gateway: g.capabilities for g in gateways if g.capabilities is not None
        }
        # Device registry id of each gateway's device, which its units hang under.
        self.gateway_devices: dict[int, str] = {}
        self.status: dict[UnitKey, UnitStatus] = {}
        self.online: dict[UnitKey, bool] = {}
        self._misses: dict[UnitKey, int] = {}
        # Fields set by a command and not yet seen in the unit's status: {field: value}, and when to stop.
        self._held: dict[UnitKey, tuple[dict[str, Any], float]] = {}
        self._subscribers: dict[UnitKey, list[Callable[[], None]]] = defaultdict(list)
        self._unsubs: list[CALLBACK_TYPE] = []
        self._poll: asyncio.Task[None] | None = None
        self.cycles = 0

    @property
    def units(self) -> list[UnitKey]:
        return [(g.gateway, unit) for g in self.gateways for unit in g.units]

    async def async_start(self) -> None:
        """Open the line, read each gateway's capabilities, read every unit once, then keep reading."""
        await self.transport.connect()
        for gateway in self.gateways:
            try:
                self.capabilities[gateway.gateway] = await self.transport.read_capabilities(gateway.gateway)
            except VrfNoReply as err:
                if gateway.gateway not in self.capabilities:
                    raise
                _LOGGER.warning(
                    "VRF gateway %s did not answer; using the capabilities read at setup (%s)",
                    gateway.gateway, err,
                )
        await self._async_poll()
        self._unsubs.append(
            async_track_time_interval(self.hass, self._start_poll, POLL_INTERVAL, name="TIS VRF poll")
        )

    async def async_stop(self) -> None:
        while self._unsubs:
            self._unsubs.pop()()
        if self._poll is not None:
            self._poll.cancel()
            await asyncio.wait([self._poll])
        await self.transport.close()

    @callback
    def subscribe(self, key: UnitKey, update: Callable[[], None]) -> CALLBACK_TYPE:
        self._subscribers[key].append(update)

        @callback
        def remove() -> None:
            self._subscribers[key].remove(update)

        return remove

    def is_online(self, key: UnitKey) -> bool:
        return self.online.get(key, False) and key in self.status

    @callback
    def _start_poll(self, _now: datetime | None = None) -> None:
        """Start a cycle unless the previous one is still running (a slow line must not queue cycles)."""
        if self._poll is not None and not self._poll.done():
            _LOGGER.debug("Previous VRF poll still running, skipping this one")
            return
        self._poll = self.entry.async_create_background_task(self.hass, self._async_poll(), "TIS VRF poll")

    async def _async_poll(self) -> None:
        """Read every unit, one gateway after another, in as few requests as the transport can."""
        self.cycles += 1
        for gateway in self.gateways:
            try:
                replies = await self.transport.read_units(gateway.gateway, gateway.units)
            except VrfConnectionError as err:
                _LOGGER.debug("VRF line %s: %s", self.transport.name, err)
                replies = dict.fromkeys(gateway.units)
            for unit, status in replies.items():
                self._record((gateway.gateway, unit), status)

    @callback
    def _record(self, key: UnitKey, status: UnitStatus | None) -> None:
        was_online = self.online.get(key)
        if status is None:
            misses = self._misses[key] = self._misses.get(key, 0) + 1
            if was_online and misses < MISSES_BEFORE_UNAVAILABLE:
                return
            self.online[key] = False
            if was_online is not False:
                _LOGGER.info("VRF unit %s on gateway %s is not answering", key[1], key[0])
                self._notify(key)
            return
        self._misses[key] = 0
        self.online[key] = True
        if was_online is False:
            _LOGGER.info("VRF unit %s on gateway %s is answering again", key[1], key[0])
        status = self._apply_held(key, status)
        if self.status.get(key) != status or was_online is not True:
            self.status[key] = status
            self._notify(key)

    def _apply_held(self, key: UnitKey, status: UnitStatus) -> UnitStatus:
        """Keep showing what was just set until the unit reports it (or the hold runs out)."""
        held = self._held.get(key)
        if held is None:
            return status
        fields, until = held
        if self.hass.loop.time() > until:
            del self._held[key]
            return status
        pending = {name: value for name, value in fields.items() if getattr(status, name) != value}
        if not pending:
            del self._held[key]
            return status
        self._held[key] = (pending, until)
        return dataclasses.replace(status, **pending)

    async def async_command(self, key: UnitKey, command: UnitCommand, **shown: Any) -> None:
        """Send a command, then show its result at once (shown: the UnitStatus fields it changes).

        Raises VrfError when the gateway did not take it.
        """
        await self.transport.write(key[0], key[1], command)
        current = self.status.get(key)
        if current is None:
            return
        fields, _ = self._held.get(key, ({}, 0.0))
        fields = {**fields, **shown}
        self._held[key] = (fields, self.hass.loop.time() + HOLD_SECONDS)
        self.status[key] = dataclasses.replace(current, **fields)
        self._notify(key)

    @callback
    def _notify(self, key: UnitKey) -> None:
        for update in list(self._subscribers.get(key, ())):
            update()


__all__ = ["GatewayConfig", "VrfError", "VrfHub"]
