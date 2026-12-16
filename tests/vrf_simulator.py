"""A software TIS-VRF-AC: up to four gateways (Modbus slaves) with up to 32 indoor units per system.

It answers like the gateway's Modbus RTU table in "TIS VRF-AC modbus Protocol" (status words from 0,
control words from 4000, capabilities at 8000-8004). Where that document is silent, the simulator makes
a choice and says so (look for "assumed"). It is a pymodbus server, so the integration's own Modbus
client talks to it over a real socket, in RTU framing (as through a transparent RS485-to-Ethernet
converter) or Modbus TCP.

Run it on its own (in an environment with Home Assistant installed, as for the tests) to point a Home
Assistant at it:

    python tests/vrf_simulator.py --port 5020 --units 1:0-0..0-27 --units 2:1-0..1-27

Tests drive it through VrfSimulator: change a unit as a wall controller would, raise a fault, lose
replies, and count requests and line bytes.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
from pathlib import Path
import sys

from pymodbus import FramerType
from pymodbus.constants import ExcCodes
from pymodbus.datastore import ModbusServerContext
from pymodbus.exceptions import NoSuchIdException
from pymodbus.server import ModbusTcpServer

# Run on its own from the repository: the integration's register model is the one it serves.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from custom_components.tis_control.vrf.model import (  # noqa: E402
    CAPABILITY_BASE,
    CAPABILITY_WORDS,
    CONTROL_BASE,
    CONTROL_WORDS,
    STATUS_WORDS,
    UNITS_PER_SYSTEM,
    Capabilities,
    Louvre,
    SpecialFeatures,
    SupportedFans,
    SupportedModes,
    UnitAddress,
    UnitStatus,
)

FULL_CAPABILITIES = Capabilities(
    brand=0xFF,  # "emulator" in the brand table
    modes=SupportedModes.COOL | SupportedModes.HEAT | SupportedModes.FAN | SupportedModes.DRY,
    fans=SupportedFans.AUTO | SupportedFans.LOW | SupportedFans.MEDIUM | SupportedFans.HIGH,
    max_temp=30,
    min_temp=16,
    special=SpecialFeatures.SWING_UP_DOWN | SpecialFeatures.SWING_LEFT_RIGHT | SpecialFeatures.MASTER_SLAVE,
)
STATUS_END = CONTROL_BASE  # status table: 0..3999


@dataclass
class SimUnit:
    power: bool = False
    setpoint: int = 24
    mode: int = 0x01
    louvre: int = 0x00
    fan: int = 0x00
    master: bool = False
    room_temp: int = 26
    fault: bool = False
    fault_code: int = 0

    def words(self) -> list[int]:
        return UnitStatus(
            power=self.power, fault=self.fault, setpoint=self.setpoint, mode=self.mode,
            louvre=Louvre.decode(self.louvre), fan=self.fan, master=self.master, room_temp=self.room_temp,
            fault_code=self.fault_code,
        ).encode()


@dataclass
class SimGateway:
    slave: int
    capabilities: Capabilities = FULL_CAPABILITIES
    units: dict[UnitAddress, SimUnit] = field(default_factory=dict)
    # Last value written to each control register (a read of the control table returns it: assumed).
    control: dict[int, int] = field(default_factory=dict)
    # Take commands without the units following them yet, as while the gateway relays them to the VRF.
    ignore_writes: bool = False

    def add_units(self, units: list[UnitAddress]) -> None:
        for unit in units:
            self.units.setdefault(unit, SimUnit())

    def read(self, address: int, count: int) -> list[int] | ExcCodes:
        if address + count <= STATUS_END:
            words: list[int] = []
            for register in range(address, address + count):
                unit = UnitAddress.from_number(register // STATUS_WORDS)
                sim = self.units.get(unit)
                # An address with no unit reads all zero (assumed: the PDF does not say).
                words.append(sim.words()[register % STATUS_WORDS] if sim else 0)
            return words
        if address >= CONTROL_BASE and address + count <= CAPABILITY_BASE:
            return [self.control.get(register, 0) for register in range(address, address + count)]
        if address >= CAPABILITY_BASE and address + count <= CAPABILITY_BASE + CAPABILITY_WORDS:
            return self.capabilities.encode()[address - CAPABILITY_BASE : address - CAPABILITY_BASE + count]
        return ExcCodes.ILLEGAL_ADDRESS

    def write(self, address: int, values: list[int]) -> ExcCodes | None:
        control_end = CONTROL_BASE + (STATUS_END // STATUS_WORDS) * CONTROL_WORDS
        if not (address >= CONTROL_BASE and address + len(values) <= control_end):
            return ExcCodes.ILLEGAL_ADDRESS
        for register, value in enumerate(values, address):
            self.control[register] = value
            number, offset = divmod(register - CONTROL_BASE, CONTROL_WORDS)
            sim = self.units.get(UnitAddress.from_number(number))
            if sim is None:
                continue  # accepted and ignored (assumed)
            if self.ignore_writes:
                continue
            if offset == 0:
                sim.power = value == 0x01  # 1 on; 2 (or 0) off
            elif offset == 1:
                sim.setpoint = max(self.capabilities.min_temp, min(self.capabilities.max_temp, value))
            elif offset == 2:
                sim.mode = value
            else:
                sim.louvre, sim.fan = value >> 8 & 0xFF, value & 0xFF
        return None


@dataclass
class Request:
    slave: int
    function: int
    address: int
    count: int


class _Context(ModbusServerContext):
    """Feeds pymodbus' request handling from the simulated gateways."""

    def __init__(self, sim: VrfSimulator) -> None:  # pylint: disable=super-init-not-called
        # The base class builds pymodbus' own register store; this context replaces it entirely.
        self._sim = sim
        self.simdevices = []

    async def async_getValues(self, device_id: int, func_code: int, address: int, count: int = 1):
        if func_code == 3:
            self._sim.handle(device_id, func_code, address, count)
            return self._sim.gateway(device_id).read(address, count)
        # The echo of a single-register write.
        return [self._sim.gateway(device_id).control.get(address, 0)]

    async def async_setValues(self, device_id: int, func_code: int, address: int, values):
        self._sim.handle(device_id, func_code, address, len(values))
        return self._sim.gateway(device_id).write(address, list(values))

    def device_ids(self) -> list[int]:
        return list(self._sim.gateways)


class VrfSimulator:
    """The gateways on one RS485 line, served over a local socket."""

    def __init__(self, framer: FramerType = FramerType.RTU) -> None:
        self.framer = framer
        self.gateways: dict[int, SimGateway] = {}
        self.requests: list[Request] = []
        # Raw frames as they arrived, to compare with the examples in the protocol document.
        self.frames: list[bytes] = []
        # The next this-many requests get no reply at all, as a lost frame on a noisy line.
        self.drop_requests = 0
        self.dropped = 0
        self._server: ModbusTcpServer | None = None
        self.port = 0

    def add_gateway(self, slave: int, units: list[UnitAddress], capabilities: Capabilities = FULL_CAPABILITIES) -> SimGateway:
        gateway = self.gateways[slave] = SimGateway(slave, capabilities)
        gateway.add_units(units)
        return gateway

    def gateway(self, slave: int) -> SimGateway:
        try:
            return self.gateways[slave]
        except KeyError:
            raise NoSuchIdException(f"no gateway {slave}") from None

    def unit(self, slave: int, unit: str | UnitAddress) -> SimUnit:
        address = UnitAddress.parse(unit) if isinstance(unit, str) else unit
        return self.gateways[slave].units[address]

    def handle(self, slave: int, function: int, address: int, count: int) -> None:
        """Count a request, or make it vanish (no reply: the client times out)."""
        if slave not in self.gateways:
            raise NoSuchIdException(f"no gateway {slave}")
        if self.drop_requests:
            self.drop_requests -= 1
            self.dropped += 1
            raise NoSuchIdException("request lost")
        self.requests.append(Request(slave, function, address, count))

    def _trace(self, sending: bool, data: bytes) -> bytes:
        if not sending:
            self.frames.append(bytes(data))
        return data

    def line_bytes(self) -> int:
        """Bytes these requests and replies take on an RS485 line in RTU framing."""
        total = 0
        for request in self.requests:
            if request.function == 3:
                total += 8 + 5 + 2 * request.count
            elif request.function == 6:
                total += 8 + 8
            else:  # 16
                total += 9 + 2 * request.count + 8
        return total

    def line_seconds(self, baudrate: int = 9600, bits_per_byte: int = 11) -> float:
        """Time those bytes take at this baud rate (11 bits a byte in 8E1), without the silent gaps."""
        return self.line_bytes() * bits_per_byte / baudrate

    async def start(self) -> int:
        self._server = ModbusTcpServer(
            _Context(self), framer=self.framer, address=("127.0.0.1", 0), ignore_missing_devices=True,
            trace_packet=self._trace,
        )
        await self._server.serve_forever(background=True)
        self.port = self._server.transport.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            await self._server.shutdown()
            self._server = None


def _parse_units(text: str) -> tuple[int, list[UnitAddress]]:
    slave, _, spans = text.partition(":")
    units: list[UnitAddress] = []
    for span in spans.split(","):
        first, _, last = span.partition("..")
        start = UnitAddress.parse(first).number
        end = UnitAddress.parse(last or first).number
        units.extend(UnitAddress.from_number(n) for n in range(start, end + 1))
    return int(slave), units


async def _main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5020)
    parser.add_argument("--tcp", action="store_true", help="Modbus TCP framing instead of RTU over TCP")
    parser.add_argument("--units", action="append", default=[], help="SLAVE:AA-BB..AA-BB[,...]")
    args = parser.parse_args()
    sim = VrfSimulator(FramerType.SOCKET if args.tcp else FramerType.RTU)
    for text in args.units or [f"1:0-0..0-{UNITS_PER_SYSTEM - 1}"]:
        sim.add_gateway(*_parse_units(text))
    server = ModbusTcpServer(_Context(sim), framer=sim.framer, address=(args.host, args.port), ignore_missing_devices=True)
    print(f"TIS-VRF-AC simulator on {args.host}:{args.port}: "
          + ", ".join(f"gateway {s} with {len(g.units)} units" for s, g in sim.gateways.items()))
    await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(_main())
