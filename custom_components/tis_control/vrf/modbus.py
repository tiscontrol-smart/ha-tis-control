"""Modbus RTU transport for TIS-VRF-AC gateways (serial RS485, or through an RS485-to-Ethernet converter).

The gateways share one RS485 line, each with its own slave id (factory default 1, set on the gateway's
web page). The line runs at 9600 baud (8E1 as shipped, 8N1 in the protocol document), so every byte
costs about 1 ms: reads are grouped into as few
requests as possible, one request at a time.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import logging
from typing import Any

from pymodbus import FramerType
from pymodbus.client import AsyncModbusSerialClient, AsyncModbusTcpClient
from pymodbus.exceptions import ConnectionException, ModbusException

from ..const import CONF_BAUDRATE, CONF_CONNECTION, CONF_PARITY, CONF_SERIAL_PORT
from .model import (
    CAPABILITY_BASE,
    CAPABILITY_WORDS,
    STATUS_WORDS,
    Capabilities,
    UnitAddress,
    UnitCommand,
    UnitStatus,
)
from .transport import VrfConnectionError, VrfNoReply, VrfTransport

_LOGGER = logging.getLogger(__name__)

CONNECTION_SERIAL = "serial"
CONNECTION_RTU_OVER_TCP = "rtu_over_tcp"
CONNECTION_TCP = "tcp"
CONNECTIONS = (CONNECTION_SERIAL, CONNECTION_RTU_OVER_TCP, CONNECTION_TCP)

DEFAULT_BAUDRATE = 9600
# The protocol document says 8N1, but a TIS-VRF-AC on the bench (firmware 139.71.00.00.007) ships its
# Modbus port (A,B "Intelligence") set to 9600 8E1. Even parity is the default; the setting is on the
# gateway's web page, and must match here.
# Stored in the config entry by name, handed to pymodbus as its letter.
PARITIES = {"even": "E", "none": "N", "odd": "O"}
DEFAULT_PARITY = "even"

# Modbus allows 125 registers in one read; 20 units are 120 of them.
MAX_UNITS_PER_READ = 125 // STATUS_WORDS
# A new request costs about as much line time as four units' status (8 + 5 bytes of framing, two silent
# gaps of 3.5 characters, and the gateway's reply delay), so units up to four apart are read in one go.
MAX_GAP_UNITS = 4
# A 120-register reply takes 0.25 s on the wire at 9600 baud; the gateway's own reply delay is unknown.
REPLY_TIMEOUT = 1.0
# A lost reply is asked again once; a lost write confirmation is sent again (writes set absolute values,
# so repeating one is harmless).
READ_ATTEMPTS = 2
WRITE_ATTEMPTS = 2
# Write order inside one command: settings first, power last, so a unit switched on starts in the mode,
# setpoint and fan speed it was given rather than in its old ones.
WRITE_ORDER = (2, 1, 3, 0)


@dataclass(frozen=True, slots=True)
class ReadBlock:
    """One read request: count units from the unit numbered first."""

    first: int
    count: int

    @property
    def register(self) -> int:
        return self.first * STATUS_WORDS

    @property
    def registers(self) -> int:
        return self.count * STATUS_WORDS


def plan_reads(
    units: Iterable[UnitAddress],
    max_units: int = MAX_UNITS_PER_READ,
    max_gap: int = MAX_GAP_UNITS,
) -> list[ReadBlock]:
    """Group units into as few consecutive-register reads as the request size allows.

    Units missing between two wanted ones are read along when the hole is at most max_gap units: cheaper
    on the line than a separate request.
    """
    numbers = sorted({unit.number for unit in units})
    blocks: list[ReadBlock] = []
    for number in numbers:
        if blocks:
            last = blocks[-1]
            end = last.first + last.count  # first number after the block
            if number - end <= max_gap and number - last.first < max_units:
                blocks[-1] = ReadBlock(last.first, number - last.first + 1)
                continue
        blocks.append(ReadBlock(number, 1))
    return blocks


def rtu_frame_bytes(blocks: Iterable[ReadBlock]) -> int:
    """Bytes on the wire for these reads in RTU framing: an 8-byte request and a 5-byte-framed reply."""
    return sum(8 + 5 + 2 * block.registers for block in blocks)


class ModbusVrfTransport(VrfTransport):
    """All gateways on one Modbus line."""

    def __init__(
        self,
        connection: str,
        *,
        device: str | None = None,
        host: str | None = None,
        port: int | None = None,
        baudrate: int = DEFAULT_BAUDRATE,
        parity: str = DEFAULT_PARITY,  # even, none or odd
        timeout: float | None = None,
    ) -> None:
        timeout = timeout or REPLY_TIMEOUT
        if connection == CONNECTION_SERIAL:
            if not device:
                raise ValueError("a serial line needs a device")
            if parity not in PARITIES:
                raise ValueError(f"unknown parity {parity}")
            self._name = f"{device} @ {baudrate} 8{PARITIES[parity]}1"
            self._client: AsyncModbusSerialClient | AsyncModbusTcpClient = AsyncModbusSerialClient(
                device,
                framer=FramerType.RTU,
                baudrate=baudrate,
                bytesize=8,
                parity=PARITIES[parity],
                stopbits=1,
                timeout=timeout,
                retries=0,
            )
        elif connection in (CONNECTION_RTU_OVER_TCP, CONNECTION_TCP):
            if not host or not port:
                raise ValueError("a network line needs a host and port")
            self._name = f"{host}:{port}"
            self._client = AsyncModbusTcpClient(
                host,
                port=port,
                framer=FramerType.RTU if connection == CONNECTION_RTU_OVER_TCP else FramerType.SOCKET,
                timeout=timeout,
                retries=0,
                reconnect_delay=1,
                reconnect_delay_max=30,
            )
        else:
            raise ValueError(f"unknown connection {connection}")
        self.connection = connection
        # One request on the line at a time: RS485 is half duplex and the gateways answer in turn.
        self._line = asyncio.Lock()
        self.requests = 0
        self.lost_replies = 0

    @property
    def name(self) -> str:
        return self._name

    async def connect(self) -> None:
        try:
            connected = await self._client.connect()
        except (OSError, ModbusException) as err:
            raise VrfConnectionError(f"cannot open {self._name}: {err}") from err
        if not connected:
            raise VrfConnectionError(f"cannot open {self._name}")

    async def close(self) -> None:
        self._client.close()

    async def _ensure_connected(self) -> None:
        if not self._client.connected:
            await self.connect()

    async def _read(self, gateway: int, register: int, count: int) -> list[int]:
        """One holding-register read (function 03), asked again once if the reply is lost."""
        await self._ensure_connected()
        last: Exception | None = None
        for _ in range(READ_ATTEMPTS):
            async with self._line:
                self.requests += 1
                try:
                    reply = await self._client.read_holding_registers(
                        register, count=count, device_id=gateway
                    )
                except ConnectionException as err:
                    raise VrfConnectionError(f"{self._name} closed: {err}") from err
                except ModbusException as err:
                    self.lost_replies += 1
                    last = err
                    continue
            if reply.isError() or len(reply.registers) != count:
                last = VrfNoReply(f"gateway {gateway} refused a read of {count} at {register}: {reply}")
                continue
            return list(reply.registers)
        raise VrfNoReply(f"gateway {gateway}: no reply to a read at {register}: {last}") from last

    async def read_capabilities(self, gateway: int) -> Capabilities:
        return Capabilities.decode(await self._read(gateway, CAPABILITY_BASE, CAPABILITY_WORDS))

    async def read_units(
        self, gateway: int, units: Iterable[UnitAddress]
    ) -> dict[UnitAddress, UnitStatus | None]:
        wanted = sorted(set(units))
        result: dict[UnitAddress, UnitStatus | None] = dict.fromkeys(wanted)
        for block in plan_reads(wanted):
            try:
                words = await self._read(gateway, block.register, block.registers)
            except VrfNoReply as err:
                _LOGGER.debug("VRF %s: %s", self._name, err)
                continue
            for offset in range(block.count):
                unit = UnitAddress.from_number(block.first + offset)
                if unit in result:
                    result[unit] = UnitStatus.decode(
                        words[offset * STATUS_WORDS : (offset + 1) * STATUS_WORDS]
                    )
        return result

    async def write(self, gateway: int, unit: UnitAddress, command: UnitCommand) -> None:
        words = command.words()
        await self._ensure_connected()
        for offset in WRITE_ORDER:
            if offset in words:
                await self._write_word(gateway, unit.control_register + offset, words[offset])

    async def _write_word(self, gateway: int, register: int, value: int) -> None:
        """One single-register write (function 06), sent again if no confirmation came back."""
        last: Exception | None = None
        for _ in range(WRITE_ATTEMPTS):
            async with self._line:
                self.requests += 1
                try:
                    reply = await self._client.write_register(register, value, device_id=gateway)
                except ConnectionException as err:
                    raise VrfConnectionError(f"{self._name} closed: {err}") from err
                except ModbusException as err:
                    self.lost_replies += 1
                    last = err
                    continue
            if reply.isError():
                last = VrfNoReply(f"gateway {gateway} refused {value} at {register}: {reply}")
                continue
            return
        raise VrfNoReply(f"gateway {gateway}: no confirmation of {value} at {register}: {last}") from last


def transport_from_config(data: Mapping[str, Any]) -> ModbusVrfTransport:
    """The Modbus line a config entry (or the config flow) describes."""
    return ModbusVrfTransport(
        data[CONF_CONNECTION],
        device=data.get(CONF_SERIAL_PORT),
        host=data.get("host"),
        port=data.get("port"),
        baudrate=data.get(CONF_BAUDRATE) or DEFAULT_BAUDRATE,
        parity=data.get(CONF_PARITY) or DEFAULT_PARITY,
    )
