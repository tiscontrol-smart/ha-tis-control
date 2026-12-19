"""Live bus state shared by all TIS entities of one config entry."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime
import logging
import math
from typing import TYPE_CHECKING, Any

from tis_smartbus import OpCode, PanelType, Telegram, TISGateway
from tis_smartbus import commands as cmd

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from . import bus, bus_sensors
from .const import (
    CONFIRM_TIMEOUT,
    KIND_BINARY_SENSOR,
    KIND_LIGHT,
    KIND_SENSOR,
    KIND_SWITCH,
    MAX_PARALLEL_READS,
    MISSES_BEFORE_UNAVAILABLE,
    POLL_INTERVAL,
    READ_ATTEMPTS,
    SEND_ATTEMPTS,
    SENSOR_POLL_INTERVAL,
)

if TYPE_CHECKING:
    from . import TISConfigEntry

_LOGGER = logging.getLogger(__name__)

Address = tuple[int, int]


class TISHub:
    """Listens to every telegram, keeps the last known state and tells entities when it changes.

    Modules announce most changes on the bus themselves (wall switches, panels, other apps), so state is
    pushed. Modules with output channels are also read every POLL_INTERVAL so a missed announcement heals
    itself, and a module that stops answering is reported unavailable.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: TISConfigEntry,
        gateway: TISGateway,
        devices: list[dict[str, Any]],
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.gateway = gateway
        self.devices = devices
        self.channels: dict[tuple[int, int, int], int] = {}
        # Last non-zero level per channel, whoever set it, so "turn on" restores it.
        self.last_on: dict[tuple[int, int, int], int] = {}
        self.panels: dict[Address, dict[PanelType, int]] = defaultdict(dict)
        self.online: dict[Address, bool] = {}
        self._subscribers: dict[Address, list[Callable[[], None]]] = defaultdict(list)
        self._unsubs: list[CALLBACK_TYPE] = []
        self._modules: set[Address] = {(d["subnet"], d["device"]) for d in devices}
        # Only modules with lighting/relay outputs answer a channel-status read; curtain, AC and scene
        # modules do not, and reading them would wrongly mark them unavailable.
        self._poll_targets: set[Address] = {
            (d["subnet"], d["device"]) for d in devices if d["type"] in (KIND_LIGHT, KIND_SWITCH)
        }
        self._read_slots = asyncio.Semaphore(MAX_PARALLEL_READS)
        # Loop time of the last level telegram heard from each module.
        self._heard: dict[Address, float] = {}
        # Polls in a row in which each module did not answer.
        self._misses: dict[Address, int] = {}
        # Channel commands waiting for the module's confirmation: (level, future) per channel.
        self._pending: dict[tuple[int, int, int], list[tuple[int, asyncio.Future[None]]]] = defaultdict(list)
        self._scan: asyncio.Task[None] | None = None
        # Last value of each sensor field, and the reads that keep them fresh: (address, read name).
        self.sensors: dict[tuple[int, int, str], int | float | bool] = {}
        self._sensor_reads: set[tuple[Address, str]] = {
            ((d["subnet"], d["device"]), d["read"])
            for d in devices
            if d["type"] in (KIND_SENSOR, KIND_BINARY_SENSOR)
        }
        self._sensor_misses: dict[tuple[Address, str], int] = {}
        self._sensor_scan: asyncio.Task[None] | None = None

    async def async_start(self) -> None:
        """Start listening to the bus, read every output module once, then keep reading them."""
        self._unsubs.append(self.gateway.add_listener(self._on_telegram))
        await asyncio.gather(self._async_scan(), self._async_scan_sensors())
        self._unsubs.append(
            async_track_time_interval(self.hass, self._start_scan, POLL_INTERVAL, name="TIS Control poll")
        )
        if self._sensor_reads:
            self._unsubs.append(
                async_track_time_interval(
                    self.hass, self._start_sensor_scan, SENSOR_POLL_INTERVAL, name="TIS Control sensor poll"
                )
            )

    async def async_stop(self) -> None:
        """Stop listening, stop a scan in progress, then close the connection."""
        while self._unsubs:
            self._unsubs.pop()()
        scans = [scan for scan in (self._scan, self._sensor_scan) if scan is not None]
        for scan in scans:
            scan.cancel()
        if scans:
            await asyncio.wait(scans)
        await bus.async_release(self.hass, self.gateway)

    @callback
    def subscribe(self, address: Address, update: Callable[[], None]) -> CALLBACK_TYPE:
        """Call update whenever the module at address changes."""
        self._subscribers[address].append(update)

        @callback
        def remove() -> None:
            self._subscribers[address].remove(update)

        return remove

    def is_online(self, address: Address) -> bool:
        """Return whether the module answered its last read.

        Curtain, AC and scene modules are not read (they do not answer a status read), so they count as
        online.
        """
        if address not in self._poll_targets:
            return True
        return self.online.get(address, False)

    @callback
    def _start_scan(self, _now: datetime | None = None) -> None:
        """Start a scan, unless the previous one is still running.

        A scan of many silent modules can outlast POLL_INTERVAL, and the timer does not wait for it, so a
        running scan makes this tick skip instead of queueing another batch of reads. The scan is a task so
        that async_stop can stop it before the connection closes.
        """
        if self._scan is not None and not self._scan.done():
            _LOGGER.debug("Previous TIS scan still running, skipping this one")
            return
        self._scan = self.entry.async_create_background_task(
            self.hass, self._async_scan(), "TIS Control scan"
        )

    async def _async_scan(self) -> None:
        """Read every output module to learn which ones answer."""
        await asyncio.gather(*(self._async_check(address) for address in sorted(self._poll_targets)))

    def sensor_value(self, address: Address, read: str, field: str) -> int | float | bool | None:
        """Return a sensor's last value, or None when it is not known or the module went silent."""
        if self._sensor_misses.get((address, read), 0) >= MISSES_BEFORE_UNAVAILABLE:
            return None
        return self.sensors.get((*address, field))

    @callback
    def _start_sensor_scan(self, _now: datetime | None = None) -> None:
        """Start a sensor scan, unless the previous one is still running (see _start_scan)."""
        if self._sensor_scan is not None and not self._sensor_scan.done():
            return
        self._sensor_scan = self.entry.async_create_background_task(
            self.hass, self._async_scan_sensors(), "TIS Control sensor scan"
        )

    async def _async_scan_sensors(self) -> None:
        await asyncio.gather(*(self._async_check_sensor(*key) for key in sorted(self._sensor_reads)))

    async def _async_check_sensor(self, address: Address, read: str) -> None:
        """Do one sensor read. _on_telegram stores the values; this only notices a silent module."""
        key = (address, read)
        async with self._read_slots:
            answered = await bus_sensors.async_read(self.gateway, address, read) is not None
        before = self._sensor_misses.get(key, 0)
        self._sensor_misses[key] = 0 if answered else before + 1
        gone = self._sensor_misses[key] >= MISSES_BEFORE_UNAVAILABLE
        if gone != (before >= MISSES_BEFORE_UNAVAILABLE):
            _LOGGER.info("TIS sensor %s.%s is %s", *address, "not answering" if gone else "answering again")
            self._notify(address)

    async def _async_check(self, address: Address) -> None:
        """Read one module and record whether it answers.

        The library hands each status reply to the bus listeners as it arrives, so _on_telegram has already
        stored the levels, in bus order; this only decides availability, as soon as this module's own read
        ends. A module heard on the bus while its read was pending is online, even if the read itself timed
        out. A lost reply is read again once, and a module that answered before is only reported gone after
        MISSES_BEFORE_UNAVAILABLE polls in a row without an answer, so a busy bus does not make it flap.
        """
        started = self.hass.loop.time()
        levels: list[int] | None = None
        for _ in range(READ_ATTEMPTS):
            async with self._read_slots:  # a few at a time: each timeout runs from its send
                levels = await self.gateway.read_channels(*address)
            if levels is not None or self._heard.get(address, -math.inf) >= started:
                break
        was_online = self.online.get(address)
        if levels is not None or self._heard.get(address, -math.inf) >= started:
            self._misses[address] = 0
            self.online[address] = True
            if was_online is False:
                _LOGGER.info("TIS module %s.%s is answering again", *address)
            self._notify(address)
            return
        misses = self._misses[address] = self._misses.get(address, 0) + 1
        if was_online and misses < MISSES_BEFORE_UNAVAILABLE:
            _LOGGER.debug("TIS module %s.%s missed a poll (%s in a row)", *address, misses)
            return
        self.online[address] = False
        if was_online is not False:
            _LOGGER.info("TIS module %s.%s is not answering", *address)
            self._notify(address)

    @callback
    def _on_telegram(self, tel: Telegram) -> None:
        address = tel.source
        if address not in self._modules:
            return
        changed = False
        levels = cmd.decode_channel_levels(tel.opcode, tel.content)
        for item in levels:
            key = (*address, item.channel)
            self.set_level(key, item.level)
            changed = True
            # A command reply confirms our command whatever level it reports (a fade reports where it is);
            # a status reply confirms it once the channel is at the level we asked for.
            for level, future in self._pending.get(key, ()):
                if not future.done() and (
                    tel.opcode == OpCode.SINGLE_CHANNEL_REPLY or item.level == level
                ):
                    future.set_result(None)
        if levels:
            self._heard[address] = self.hass.loop.time()
            self._misses[address] = 0
        for name, value in bus_sensors.decode(tel.opcode, tel.content).items():
            if self.sensors.get((*address, name)) != value:
                self.sensors[(*address, name)] = value
                changed = True
        if tel.opcode == OpCode.PANEL_CONTROL_REPLY:
            field = cmd.decode_panel(tel.content)
            if field is not None:
                self.panels[address][field[0]] = field[1]
                changed = True
        if not changed:
            return
        if self.online.get(address) is False:
            _LOGGER.info("TIS module %s.%s is answering again", *address)
        self.online[address] = True
        self._notify(address)

    async def async_set_channel(self, key: tuple[int, int, int], level: int, ramp_seconds: int = 0) -> bool:
        """Set a channel and wait for the module to confirm it, sending again if the bus lost it.

        Returns False when no confirmation came after SEND_ATTEMPTS sends. Raises TISConnectionError when
        the connection is closed.
        """
        for attempt in range(1, SEND_ATTEMPTS + 1):
            future: asyncio.Future[None] = self.hass.loop.create_future()
            waiter = (level, future)
            self._pending[key].append(waiter)
            try:
                self.gateway.set_channel(*key, level, ramp_seconds)
                try:
                    async with asyncio.timeout(CONFIRM_TIMEOUT):
                        await future
                except TimeoutError:
                    _LOGGER.debug("TIS %s.%s channel %s: no confirmation (send %s)", *key, attempt)
                    continue
                return True
            finally:
                self._pending[key].remove(waiter)
                if not self._pending[key]:
                    del self._pending[key]
        return False

    @callback
    def set_level(self, key: tuple[int, int, int], level: int) -> None:
        """Store a channel level, remembering it when the channel is on."""
        self.channels[key] = level
        if level > 0:
            self.last_on[key] = level

    @callback
    def _notify(self, address: Address) -> None:
        for update in list(self._subscribers.get(address, ())):
            update()
