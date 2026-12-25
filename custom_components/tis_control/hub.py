"""Live bus state shared by all TIS entities of one config entry."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Callable
import dataclasses
from datetime import datetime
import logging
import math
from typing import TYPE_CHECKING, Any

from tis_smartbus import OpCode, PanelType, Telegram, TISConnectionError, TISGateway
from tis_smartbus import commands as cmd

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from . import bus, bus_sensors, hvac
from .const import (
    CONFIRM_TIMEOUT,
    DOMAIN,
    HVAC_SETTLE,
    KIND_CLIMATE,
    KIND_FAN,
    KIND_LIGHT,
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


def stand_alone_issue(entry_id: str, address: Address) -> str:
    """The id of a module's "Stand Alone is off" message in Repairs."""
    return f"hvac_stand_alone_{entry_id}_{address[0]}_{address[1]}"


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
        # Only modules with lighting/relay outputs answer a channel-status read; curtain and scene modules
        # and AC panels do not, and reading them would wrongly mark them unavailable.
        self._poll_targets: set[Address] = {
            (d["subnet"], d["device"])
            for d in devices
            # A curtain made of two relays, and a motor that reports its position, are read the same way.
            # What has a read of its own (Zigbee devices, an air purifier) is not.
            if (d["type"] in (KIND_LIGHT, KIND_SWITCH, KIND_FAN) and "read" not in d)
            or "open" in d
            or d.get("position")
        }
        # HVAC modules do report their whole state, and so do the thermostats that answered when they were
        # looked for; the other climate addresses are wall panels, which only announce changes. A Studio list does not say
        # which is which, so those are asked once at the start.
        # Floor heating is none of these: its state comes with the sensor reads.
        climates = [d for d in devices if d["type"] == KIND_CLIMATE and "read" not in d]
        self.thermostats: set[Address] = {(d["subnet"], d["device"]) for d in climates if d.get("thermostat")}
        # Extra reads a thermostat did not answer, so they are not asked for at every poll.
        self._unanswered: set[tuple[Address, int]] = set()
        self._climates: set[Address] = {(d["subnet"], d["device"]) for d in climates}
        self.hvac_modules: set[Address] = {
            (d["subnet"], d["device"]) for d in climates if d.get("model") == hvac.MODEL
        } | self.thermostats
        # Whether an address can be read at all is kept per address; one with outputs as well is read for both.
        self._output_modules = set(self._poll_targets)
        self._poll_targets |= self.hvac_modules
        self._maybe_hvac: set[Address] = {
            (d["subnet"], d["device"]) for d in climates if not d.get("model")
        } - self._poll_targets
        self.hvac_status: dict[Address, hvac.Status] = {}
        self.stand_alone: dict[Address, bool] = {}
        self.fahrenheit: dict[Address, bool] = {}
        self.hvac_limits: dict[Address, dict[PanelType, tuple[int, int]]] = {}
        self._hvac_locks: dict[Address, asyncio.Lock] = defaultdict(asyncio.Lock)
        # Timers of the reads that follow a command, to learn what the module made of it.
        self._hvac_settle: dict[Address, CALLBACK_TYPE] = {}
        self._read_slots = asyncio.Semaphore(MAX_PARALLEL_READS)
        # Loop time of the last level telegram heard from each module.
        self._heard: dict[Address, float] = {}
        # Polls in a row in which each module did not answer.
        self._misses: dict[Address, int] = {}
        # Channel commands waiting for the module's confirmation: (level, future) per channel.
        self._pending: dict[tuple[int, int, int], list[tuple[int, asyncio.Future[None]]]] = defaultdict(list)
        self._scan: asyncio.Task[None] | None = None
        # Last value of each sensor field, and the reads that keep them fresh: (address, read name).
        self.sensors: dict[tuple[int, int, str], int | float | bool | str] = {}
        self._sensor_reads: set[tuple[Address, str]] = {
            ((d["subnet"], d["device"]), d["read"])
            for d in devices
            if "read" in d
        }
        # The weather station's wind speed is meaningless without the unit chosen on it.
        self._sensor_reads |= {(address, "wind_unit") for address, read in self._sensor_reads if read == "weather"}
        # One question at a time per module: several of its reads and commands share a reply code.
        self._module_locks: dict[Address, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._sensor_misses: dict[tuple[Address, str], int] = {}
        self._sensor_scan: asyncio.Task[None] | None = None

    async def async_start(self) -> None:
        """Start listening to the bus, read every output module once, then keep reading them."""
        self._unsubs.append(self.gateway.add_listener(self._on_telegram))
        await asyncio.gather(*(self._async_ask_hvac(address) for address in sorted(self._maybe_hvac)))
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
        while self._hvac_settle:
            self._hvac_settle.popitem()[1]()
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

        Curtain and scene modules and AC wall panels are not read (they do not answer a status read), so
        they count as online.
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

    def sensor_online(self, address: Address, read: str) -> bool:
        """Return whether this read has been answered and the module has not gone silent since."""
        return self._sensor_misses.get((address, read), MISSES_BEFORE_UNAVAILABLE) < MISSES_BEFORE_UNAVAILABLE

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
        """Do one sensor read, store what it says and notice a silent module."""
        key = (address, read)
        async with self._module_locks[address], self._read_slots:
            fields = await bus_sensors.async_read(self.gateway, address, read)
        # Most values are already stored: _on_telegram hears the reply too. A zone's are only known here.
        answered = fields is not None
        if self._store(address, fields or {}):
            self._notify(address)
        before = self._sensor_misses.get(key, MISSES_BEFORE_UNAVAILABLE)
        self._sensor_misses[key] = 0 if answered else before + 1
        gone = self._sensor_misses[key] >= MISSES_BEFORE_UNAVAILABLE
        if gone != (before >= MISSES_BEFORE_UNAVAILABLE):
            _LOGGER.info("TIS sensor %s.%s is %s", *address, "not answering" if gone else "answering again")
            self._notify(address)

    @callback
    def _store(self, address: Address, fields: bus_sensors.Fields) -> bool:
        """Remember the values of a reply. Returns whether any of them changed."""
        changed = False
        for name, value in fields.items():
            if self.sensors.get((*address, name)) != value:
                self.sensors[(*address, name)] = value
                changed = True
        return changed

    @callback
    def set_fields(self, address: Address, fields: bus_sensors.Fields) -> None:
        """Store what a command has just set, ahead of the read that will confirm it."""
        if self._store(address, fields):
            self._notify(address)

    async def async_command(
        self,
        address: Address,
        opcode: int,
        content: bytes,
        reply: int,
        accepted: Callable[[bytes], bool],
        read: str | None,
    ) -> bool:
        """Send a command until the module confirms it, then do ``read``, if any, to learn its new state.

        Returns False when it was not confirmed. Raises TISConnectionError when the connection is closed.
        """
        async with self._module_locks[address]:
            for _ in range(SEND_ATTEMPTS):
                answer = await self.gateway.request(opcode, *address, content, reply, 1.0)
                if answer is not None and accepted(answer.content):
                    break
            else:
                return False
        if read is not None:
            await self._async_check_sensor(address, read)
        return True

    async def _async_check(self, address: Address) -> None:
        """Read one module and record whether it answers.

        The library hands each status reply to the bus listeners as it arrives, so _on_telegram has already
        stored the levels, in bus order; this only decides availability, as soon as this module's own read
        ends. A module heard on the bus while its read was pending is online, even if the read itself timed
        out. A lost reply is read again once, and a module that answered before is only reported gone after
        MISSES_BEFORE_UNAVAILABLE polls in a row without an answer, so a busy bus does not make it flap.
        """
        started = self.hass.loop.time()
        answered = False
        for _ in range(READ_ATTEMPTS):
            async with self._read_slots:  # a few at a time: each timeout runs from its send
                if address in self.hvac_modules:
                    answered = await self._async_read_hvac(address)
                if address in self._output_modules:
                    answered = await self.gateway.read_channels(*address) is not None or answered
            if answered or self._heard.get(address, -math.inf) >= started:
                break
        was_online = self.online.get(address)
        if answered or self._heard.get(address, -math.inf) >= started:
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

    async def _async_ask_hvac(self, address: Address) -> None:
        """Ask a climate address of unknown model once. _on_telegram notes the type of what answers."""
        async with self._read_slots:
            await self.gateway.request(hvac.STATUS, *address, b"", hvac.STATUS_REPLY, 1.0)

    async def _async_read_hvac(self, address: Address) -> bool:
        """Read an HVAC module's state, Stand Alone setting, unit and limits. _on_telegram stores them."""
        if address in self.thermostats:
            return await self._async_read_thermostat(address)
        unit_first = address not in self.fahrenheit  # so that no number is shown in the wrong unit
        if unit_first:
            await self._async_read_hvac_unit(address)
        if await self.gateway.request(hvac.STATUS, *address, b"", hvac.STATUS_REPLY, 1.0) is None:
            return False
        await self.gateway.request(hvac.OPTION, *address, hvac.STAND_ALONE_READ, hvac.OPTION_REPLY, 1.0)
        if not unit_first or address not in self.fahrenheit:
            await self._async_read_hvac_unit(address)
        if address not in self.hvac_status:  # the unit turned out to have changed
            await self.gateway.request(hvac.STATUS, *address, b"", hvac.STATUS_REPLY, 1.0)
        await self.gateway.request(hvac.LIMITS, *address, hvac.LIMITS_READ, hvac.LIMITS_REPLY, 1.0)
        return address in self.hvac_status

    async def _async_read_thermostat(self, address: Address) -> bool:
        """A thermostat has the same state frame as an HVAC module, but not always its unit and limits."""
        for opcode, content, reply in (
            (hvac.UNIT, b"", hvac.UNIT_REPLY),
            (hvac.LIMITS, hvac.LIMITS_READ, hvac.LIMITS_REPLY),
        ):
            if (address, opcode) in self._unanswered:
                continue
            if await self.gateway.request(opcode, *address, content, reply, 1.0) is None:
                self._unanswered.add((address, opcode))
        if await self.gateway.request(hvac.STATUS, *address, b"", hvac.STATUS_REPLY, 1.0) is None:
            # Silent altogether: what it can answer is found out again once it is back.
            self._unanswered = {key for key in self._unanswered if key[0] != address}
            return False
        return address in self.hvac_status

    async def _async_read_hvac_unit(self, address: Address) -> None:
        await self.gateway.request(hvac.UNIT, *address, b"", hvac.UNIT_REPLY, 1.0)

    @callback
    def _forget_hvac_temperatures(self, address: Address) -> None:
        """The module has reset its setpoints: do not show the old ones, nor send them back with a command."""
        self.hvac_status.pop(address, None)
        self.hvac_limits.pop(address, None)
        for kind in hvac.SETPOINTS:
            self.panels[address].pop(kind, None)

    @callback
    def _read_hvac_soon(self, address: Address) -> None:
        """Read a module again once it has acted on a command, whoever sent it."""
        if (cancel := self._hvac_settle.pop(address, None)) is not None:
            cancel()

        async def read(_now: datetime) -> None:
            self._hvac_settle.pop(address, None)
            try:
                await self._async_read_hvac(address)
            except TISConnectionError:
                _LOGGER.debug("TIS module %s.%s: connection closed before the read after a command", *address)

        self._hvac_settle[address] = async_call_later(self.hass, HVAC_SETTLE, read)

    async def async_set_hvac(self, address: Address, changes: dict[PanelType, int], dry: int | None = None) -> bool:
        """Change some fields of an HVAC module, which only takes its whole state at once.

        ``dry`` is the setpoint of the dry mode, which wall panels have no field for.

        Returns False when the state to start from could not be read or the module did not accept the
        command. Raises TISConnectionError when the connection is closed.
        """
        async with self._hvac_locks[address]:
            if address not in self.hvac_status and not await self._async_read_hvac(address):
                return False
            for _ in range(SEND_ATTEMPTS):
                # Built for each send: a wall panel may have changed another field meanwhile.
                fourth = self.hvac_status[address].fourth if dry is None else dry
                content = hvac.encode_set({**self.panels[address], **changes}, fourth)
                reply = await self.gateway.request(hvac.SET, *address, content, hvac.SET_REPLY, 1.0)
                if reply is not None and hvac.accepted(reply.content):
                    self.panels[address].update(changes)
                    self.hvac_status[address] = dataclasses.replace(self.hvac_status[address], fourth=fourth)
                    self._notify(address)
                    return True
        return False

    @callback
    def _set_stand_alone(self, address: Address, on: bool) -> None:
        """Remember the setting, and tell the user in Repairs while commands cannot reach the outputs."""
        self.stand_alone[address] = on
        issue_id = stand_alone_issue(self.entry.entry_id, address)
        if on:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="hvac_stand_alone",
            translation_placeholders={"module": f"{address[0]}.{address[1]}"},
        )

    @callback
    def _on_hvac_telegram(self, address: Address, tel: Telegram) -> bool:
        """Store what an HVAC module says about itself. Returns whether an entity must be updated."""
        changed = False
        if address not in self.hvac_modules:
            self.hvac_modules.add(address)
            self._poll_targets.add(address)
            changed = True
        if (status := hvac.decode_status(tel.opcode, tel.content)) is not None:
            self._heard[address] = self.hass.loop.time()
            self._misses[address] = 0
            self.hvac_status[address] = status
            self.panels[address].update(status.fields)
            if status.demand is None:
                self._read_hvac_soon(address)
            changed = True
        fahrenheit = hvac.decode_fahrenheit(tel.opcode, tel.content)
        if fahrenheit is not None and fahrenheit != (known := self.fahrenheit.get(address)):
            self.fahrenheit[address] = fahrenheit
            if known is not None:
                self._forget_hvac_temperatures(address)
                self._read_hvac_soon(address)
            changed = True
        if tel.opcode == hvac.UNIT_SET_REPLY:  # a tool has written the setting; the reply has no unit
            self.fahrenheit.pop(address, None)
            self._forget_hvac_temperatures(address)
            self._read_hvac_soon(address)
            changed = True
        limits = hvac.decode_limits(tel.opcode, tel.content)
        if limits and limits != self.hvac_limits.get(address):
            self.hvac_limits[address] = limits
            changed = True
        stand_alone = hvac.decode_stand_alone(tel.opcode, tel.content)
        if stand_alone is not None and stand_alone != self.stand_alone.get(address):
            self._set_stand_alone(address, stand_alone)
            changed = True
        return changed

    @callback
    def _on_telegram(self, tel: Telegram) -> None:
        address = tel.source
        if address not in self._modules:
            return
        changed = False
        if address in self.thermostats or (tel.device_type == hvac.DEVICE_TYPE and address in self._climates):
            changed = self._on_hvac_telegram(address, tel)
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
        changed |= self._store(address, bus_sensors.decode(tel.opcode, tel.content))
        if tel.opcode == OpCode.PANEL_CONTROL_REPLY:
            field = cmd.decode_panel(tel.content)
            if field is not None and address in self.hvac_modules and field[0] in hvac.SETPOINTS:
                # An HVAC module reports the setpoint of the mode it is in as the cooling one, whatever the
                # mode. Stored as that, the next command would write it into the module. Read them instead.
                if address not in self._hvac_settle:
                    self._read_hvac_soon(address)
            elif field is not None:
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
