"""TIS bus transport for TIS-VRF-AC gateways: through a TIS IP gateway (IP-COM-PORT) instead of RS485.

The TIS-VRF-AC also sits on the TIS bus, with its own subnet and device address, and answers the
commands TIS's configuration tool uses on its "AC Status" page. Read from that tool and checked on a
TIS-VRF-AC (firmware 139.71.00.00.007, simulator mode) against the gateway's own web page:

- read a unit:  0x201E [00 01 N]  ->  0x201F [00 01 N, on, -, -, setpoint, mode, fan, room temperature]
  (the bytes marked "-" read 0 while the unit is off, so mode and fan are taken from bytes 7 and 8)
- set a unit:   0x201E [01 01 N, on, mode, fan, setpoint, mode, fan, 00]  ->  0x201F [01 01 N, F8]
- list units:   0x2024 [8E]  ->  0x2025 [8E, ?, count, N...]

N is the indoor unit's number on that gateway, from 1. Mode and fan use TIS's own values, not the
Modbus ones (see TIS_MODES, TIS_FANS). A command always carries the whole state (power, mode, fan,
setpoint), so the transport keeps the last state read for every unit and fills in what a command does
not change.

The TIS bus says nothing about the system's capabilities, faults, master unit or vanes, so every gateway
reports a fixed set (TIS_BUS_CAPABILITIES), no faults and no swing.

A "gateway" id here is subnet * 256 + device of the TIS-VRF-AC on the bus.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable

from tis_smartbus import Telegram, TISConnectionError, TISGateway

from .model import (
    DEFAULT_MAX_TEMP,
    DEFAULT_MIN_TEMP,
    Capabilities,
    FanSpeed,
    Louvre,
    Mode,
    Power,
    SpecialFeatures,
    SupportedFans,
    SupportedModes,
    UnitAddress,
    UnitCommand,
    UnitStatus,
)
from .transport import VrfConnectionError, VrfNoReply, VrfTransport

_LOGGER = logging.getLogger(__name__)

# Stored in a VRF entry's CONF_CONNECTION, next to the Modbus connections of modbus.py.
CONNECTION_TIS_BUS = "tis_bus"

OP_UNIT = 0x201E
OP_UNIT_REPLY = 0x201F
OP_EXTENDED = 0x2024
OP_EXTENDED_REPLY = 0x2025
EXT_UNIT_LIST = 0x8E
WRITE_OK = 0xF8

# TIS value -> Mode, as checked on the gateway's web page. 3 (automatic) is accepted and echoed by the
# gateway, but its simulator showed cool, so it is not offered; it shows as the raw "automatic" value 0x05.
TIS_MODES = {0: Mode.COOL, 1: Mode.HEAT, 2: Mode.FAN, 4: Mode.DRY}
TIS_AUTO_MODE = 3
AUTO_MODE_CODE = 0x05
MODES_TO_TIS = {mode: value for value, mode in TIS_MODES.items()}
# TIS value -> FanSpeed. 0 (automatic) is echoed, but the simulator showed low: not offered either.
TIS_FANS = {0: FanSpeed.AUTO, 1: FanSpeed.HIGH, 2: FanSpeed.MEDIUM, 3: FanSpeed.LOW}
FANS_TO_TIS = {fan: value for value, fan in TIS_FANS.items()}

TIS_BUS_CAPABILITIES = Capabilities(
    brand=0x00,
    modes=SupportedModes.COOL | SupportedModes.HEAT | SupportedModes.FAN | SupportedModes.DRY,
    fans=SupportedFans.HIGH | SupportedFans.MEDIUM | SupportedFans.LOW,
    max_temp=DEFAULT_MAX_TEMP,
    min_temp=DEFAULT_MIN_TEMP,
    special=SpecialFeatures(0),
)

# Measured on the bench: about 0.1 s from request to reply through an IP-COM-PORT.
REPLY_TIMEOUT = 1.0
ATTEMPTS = 2
MAX_UNIT_NUMBER = 255


def gateway_id(subnet: int, device: int) -> int:
    if not (1 <= subnet <= 254 and 1 <= device <= 254):
        raise ValueError(f"no such TIS address {subnet}/{device}")
    return subnet << 8 | device


def gateway_address(gateway: int) -> tuple[int, int]:
    return gateway >> 8, gateway & 0xFF


def parse_modules(text: str) -> list[int]:
    """Parse "1/180, 1/181" into gateway ids. Raises ValueError."""
    ids: list[int] = []
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        subnet, sep, device = part.replace(".", "/").partition("/")
        if not sep:
            raise ValueError(f"{part} is not subnet/device")
        ids.append(gateway_id(int(subnet), int(device)))
    if not ids:
        raise ValueError("no modules")
    return sorted(set(ids))


def unit_number(unit: UnitAddress) -> int:
    """The unit's number on the TIS bus (from 1)."""
    return unit.number + 1


def unit_for_number(number: int) -> UnitAddress:
    return UnitAddress.from_number(number - 1)


def decode_status(content: bytes) -> tuple[UnitStatus, list[int]]:
    """Decode a 0x201F read reply. Returns the status and the raw [on, mode, fan, setpoint] in TIS values."""
    on, setpoint, tis_mode, tis_fan, room = content[3], content[6], content[7], content[8], content[9]
    mode = TIS_MODES.get(tis_mode)
    if mode is not None:
        mode_code = int(mode)
    elif tis_mode == TIS_AUTO_MODE:
        mode_code = AUTO_MODE_CODE
    else:
        mode_code = 0x80 | tis_mode
    fan = TIS_FANS.get(tis_fan)
    status = UnitStatus(
        power=on == 1,
        fault=False,
        setpoint=setpoint,
        mode=mode_code,
        louvre=Louvre(),
        fan=int(fan) if fan is not None else 0x80 | tis_fan,
        master=False,
        room_temp=room,
        fault_code=0,
        raw=tuple(content),
    )
    return status, [on, tis_mode, tis_fan, setpoint]


class TisBusVrfTransport(VrfTransport):
    """Reads and writes TIS-VRF-AC gateways through a TIS IP gateway on the LAN."""

    def __init__(
        self,
        host: str,
        port: int,
        acquire: Callable[[], Awaitable[TISGateway]],
        release: Callable[[TISGateway], Awaitable[None]],
    ) -> None:
        self.host = host
        self.port = port
        self._acquire = acquire
        self._release = release
        self._bus: TISGateway | None = None
        self._unsub: Callable[[], None] | None = None
        # (source, reply opcode, content prefix, future) of every request waiting for its reply.
        self._waiters: list[tuple[tuple[int, int], int, bytes, asyncio.Future[bytes]]] = []
        # One request at a time: the gateway answers in order and the bus is shared with everything else.
        self._lock = asyncio.Lock()
        # Last [on, mode, fan, setpoint] (TIS values) read from each unit, to fill in a command.
        self._state: dict[tuple[int, int], list[int]] = {}

    @property
    def name(self) -> str:
        return f"TIS bus via {self.host}:{self.port}"

    def gateway_label(self, gateway: int) -> str:
        subnet, device = gateway_address(gateway)
        return f"{subnet}/{device}"

    def unit_label(self, unit: UnitAddress) -> str:
        return str(unit_number(unit))

    async def connect(self) -> None:
        if self._bus is not None:
            return
        try:
            self._bus = await self._acquire()
        except TISConnectionError as err:
            raise VrfConnectionError(str(err)) from err
        self._unsub = self._bus.add_listener(self._on_telegram)

    async def close(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        for *_, future in self._waiters:
            if not future.done():
                future.cancel()
        self._waiters.clear()
        if self._bus is not None:
            bus, self._bus = self._bus, None
            await self._release(bus)

    def _on_telegram(self, telegram: Telegram) -> None:
        for source, opcode, prefix, future in self._waiters:
            if (
                not future.done()
                and telegram.opcode == opcode
                and telegram.source == source
                and telegram.content.startswith(prefix)
            ):
                future.set_result(telegram.content)

    async def _ask(self, gateway: int, opcode: int, content: bytes, reply: int, prefix: bytes) -> bytes:
        """Send and return the matching reply's content. Raises VrfNoReply or VrfConnectionError."""
        if self._bus is None:
            raise VrfConnectionError("not connected")
        subnet, device = gateway_address(gateway)
        # Send straight to the IP gateway the user named. The bus library broadcasts to 255.255.255.255
        # until a reply teaches it the route, and on a machine with more than one address that broadcast
        # can leave from an address the IP gateway cannot answer, so the first reply would never come.
        self._bus.routes.setdefault((subnet, device), self.host)
        async with self._lock:
            for _ in range(ATTEMPTS):
                future: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
                waiter = ((subnet, device), reply, prefix, future)
                self._waiters.append(waiter)
                try:
                    self._bus.send(opcode, subnet, device, content)
                    return await asyncio.wait_for(future, REPLY_TIMEOUT)
                except TimeoutError:
                    continue
                except TISConnectionError as err:
                    raise VrfConnectionError(str(err)) from err
                finally:
                    self._waiters.remove(waiter)
        raise VrfNoReply(f"{subnet}/{device} did not answer 0x{opcode:04X} {content.hex()}")

    async def list_units(self, gateway: int) -> list[UnitAddress]:
        content = await self._ask(
            gateway, OP_EXTENDED, bytes([EXT_UNIT_LIST]), OP_EXTENDED_REPLY, bytes([EXT_UNIT_LIST])
        )
        if len(content) < 3:
            raise VrfNoReply(f"short unit list from {self.gateway_label(gateway)}: {content.hex()}")
        count = content[2]
        numbers = [n for n in content[3 : 3 + count] if 1 <= n <= MAX_UNIT_NUMBER]
        return sorted(unit_for_number(n) for n in numbers)

    async def read_capabilities(self, gateway: int) -> Capabilities:
        """The TIS bus has no capability read; asking for the unit list checks the gateway is there."""
        await self.list_units(gateway)
        return TIS_BUS_CAPABILITIES

    async def _read_unit(self, gateway: int, unit: UnitAddress) -> UnitStatus:
        number = unit_number(unit)
        prefix = bytes([0x00, 0x01, number])
        content = await self._ask(gateway, OP_UNIT, prefix, OP_UNIT_REPLY, prefix)
        if len(content) < 10:
            raise VrfNoReply(f"short status of unit {number} on {self.gateway_label(gateway)}: {content.hex()}")
        status, state = decode_status(content)
        self._state[(gateway, number)] = state
        return status

    async def read_units(
        self, gateway: int, units: Iterable[UnitAddress]
    ) -> dict[UnitAddress, UnitStatus | None]:
        result: dict[UnitAddress, UnitStatus | None] = {}
        for unit in units:
            try:
                result[unit] = await self._read_unit(gateway, unit)
            except VrfNoReply as err:
                _LOGGER.debug("%s", err)
                result[unit] = None
        return result

    async def write(self, gateway: int, unit: UnitAddress, command: UnitCommand) -> None:
        number = unit_number(unit)
        if (gateway, number) not in self._state:
            await self._read_unit(gateway, unit)
        on, mode, fan, setpoint = self._state[(gateway, number)]
        if command.power is not None:
            on = 1 if command.power is Power.ON else 0
        if command.mode is not None:
            mode = MODES_TO_TIS[Mode(command.mode)]
        if command.louvre_fan is not None:
            wanted = command.louvre_fan & 0xFF
            try:
                fan = FANS_TO_TIS[FanSpeed(wanted)]
            except ValueError as err:
                raise VrfNoReply(f"fan value 0x{wanted:02X} has no TIS bus value") from err
        if command.setpoint is not None:
            setpoint = command.setpoint
        content = bytes([0x01, 0x01, number, on, mode, fan, setpoint, mode, fan, 0x00])
        reply = await self._ask(gateway, OP_UNIT, content, OP_UNIT_REPLY, content[:3])
        if len(reply) < 4 or reply[3] != WRITE_OK:
            raise VrfNoReply(f"unit {number} on {self.gateway_label(gateway)} refused: {reply.hex()}")
        self._state[(gateway, number)] = [on, mode, fan, setpoint]
