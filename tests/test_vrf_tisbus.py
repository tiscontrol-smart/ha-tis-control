"""VRF units over the TIS bus: the transport, the config flow and the entities, against a simulated
TIS-VRF-AC that answers like the one on the bench (firmware 139.71.00.00.007)."""

from __future__ import annotations

from collections.abc import Callable, Generator
from dataclasses import dataclass
from unittest.mock import patch

import pytest
from homeassistant import config_entries
from homeassistant.components.climate import (
    ATTR_FAN_MODE,
    ATTR_FAN_MODES,
    ATTR_HVAC_MODE,
    ATTR_HVAC_MODES,
)
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry
from tis_smartbus import Telegram

from custom_components.tis_control import bus
from custom_components.tis_control.const import DOMAIN
from custom_components.tis_control.vrf import tisbus
from custom_components.tis_control.vrf.discovery import async_discover
from custom_components.tis_control.vrf.model import FanSpeed, Mode, Power, UnitAddress, UnitCommand
from custom_components.tis_control.vrf.tisbus import (
    TisBusVrfTransport,
    decode_status,
    gateway_id,
    parse_modules,
)
from custom_components.tis_control.vrf.transport import VrfNoReply

VRF = (1, 180)
VRF_ID = gateway_id(*VRF)
UNIT = "climate.vrf_unit_2_gateway_1_180"


@dataclass
class SimUnit:
    on: int = 0
    mode: int = 2  # TIS values: fan
    fan: int = 3  # low
    setpoint: int = 26
    room: int = 26


class FakeVrfBus:
    """Stands in for tis_smartbus.TISGateway with one TIS-VRF-AC behind it, answering 0x201E and 0x2024."""

    instances: list[FakeVrfBus] = []

    def __init__(self, host: str, port: int = 6000, **_: object) -> None:
        self.host, self.port = host, port
        self.listeners: list[Callable[[Telegram], None]] = []
        self.units = {n: SimUnit(room=20 + n) for n in range(1, 9)}
        self.silent = False
        self.connects = self.closes = 0
        self.sent: list[tuple[int, int, int, bytes]] = []
        self.routes: dict[tuple[int, int], str] = {}
        self.drop: dict[int, int] = {}  # unit number -> how many status reads it still leaves unanswered
        FakeVrfBus.instances.append(self)

    async def connect(self) -> None:
        self.connects += 1

    async def close(self) -> None:
        self.closes += 1

    def add_listener(self, listener: Callable[[Telegram], None]) -> Callable[[], None]:
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    def _reply(self, opcode: int, content: bytes) -> None:
        tel = Telegram(VRF[0], VRF[1], 0x8089, opcode, 255, 255, content, True)
        for listener in list(self.listeners):
            listener(tel)

    def send(self, opcode: int, subnet: int, device: int, content: bytes = b"") -> None:
        self.sent.append((opcode, subnet, device, content))
        if self.silent or (subnet, device) != VRF:
            return
        if opcode == 0x2024 and content[:1] == b"\x8e":
            self._reply(0x2025, bytes([0x8E, 0x20, len(self.units), *sorted(self.units)]))
        elif opcode == 0x201E and content[:2] == b"\x00\x01":
            unit = self.units.get(content[2])
            if unit is None:
                return
            if self.drop.get(content[2], 0) > 0:
                self.drop[content[2]] -= 1
                return
            on_mode, on_fan = (unit.mode, unit.fan) if unit.on else (0, 0)
            self._reply(0x201F, bytes([0, 1, content[2], unit.on, on_mode, on_fan, unit.setpoint, unit.mode, unit.fan, unit.room]))
        elif opcode == 0x201E and content[:2] == b"\x01\x01" and len(content) == 10:
            unit = self.units.get(content[2])
            if unit is None:
                return
            unit.on, unit.mode, unit.fan, unit.setpoint = content[3], content[4], content[5], content[6]
            self._reply(0x201F, bytes([1, 1, content[2], 0xF8]))


@pytest.fixture
def vrf_bus() -> Generator[type[FakeVrfBus]]:
    FakeVrfBus.instances = []
    with (
        patch("custom_components.tis_control.TISGateway", FakeVrfBus),
        patch.object(tisbus, "REPLY_TIMEOUT", 0.05),
    ):
        yield FakeVrfBus


def _transport(hass: HomeAssistant) -> TisBusVrfTransport:
    async def acquire():
        return await bus.async_acquire(hass, "192.168.1.200", 6000, FakeVrfBus)

    async def release(gateway) -> None:
        await bus.async_release(hass, gateway)

    return TisBusVrfTransport("192.168.1.200", 6000, acquire, release)


def test_addresses_and_status_decoding() -> None:
    assert parse_modules("1/180, 1.181;1/180") == [gateway_id(1, 180), gateway_id(1, 181)]
    with pytest.raises(ValueError):
        parse_modules("180")
    with pytest.raises(ValueError):
        parse_modules("0/180")
    # Bench reply for an off unit (fan mode, low fan): bytes 4/5 read 0, mode and fan come from 7/8.
    status, state = decode_status(bytes.fromhex("0001010000001a02031a"))
    assert not status.power and status.known_mode is Mode.FAN and status.known_fan is FanSpeed.LOW
    assert (status.setpoint, status.room_temp, state) == (26, 26, [0, 2, 3, 26])
    # Bench reply after "on, cool, high, 22".
    status, _ = decode_status(bytes.fromhex("0001050100011600011e"))
    assert status.power and status.known_mode is Mode.COOL and status.known_fan is FanSpeed.HIGH
    assert (status.setpoint, status.room_temp) == (22, 30)
    # Bench reply after "automatic, auto fan": bytes 4/5 echo the command, bytes 7/8 hold what the unit
    # really runs (cool, low), which is also what the gateway's web page showed.
    status, _ = decode_status(bytes.fromhex("0001050103001900031e"))
    assert status.known_mode is Mode.COOL and status.known_fan is FanSpeed.LOW
    # A unit reporting automatic shows the raw "automatic" code, not a mode we offer.
    status, _ = decode_status(bytes.fromhex("0001050103001903031e"))
    assert status.known_mode is None and status.mode == 0x05


async def test_transport_lists_reads_and_writes(hass: HomeAssistant, vrf_bus: type[FakeVrfBus]) -> None:
    transport = _transport(hass)
    await transport.connect()
    sim = vrf_bus.instances[0]
    units = await transport.list_units(VRF_ID)
    assert units == [UnitAddress(0, i) for i in range(8)]
    assert [transport.unit_label(u) for u in units[:2]] == ["1", "2"]
    assert transport.gateway_label(VRF_ID) == "1/180"
    # Requests go straight to the IP gateway that was named, not to a LAN broadcast.
    assert sim.routes[(1, 180)] == transport.host

    statuses = await transport.read_units(VRF_ID, [UnitAddress(0, 1), UnitAddress(0, 20)])
    assert statuses[UnitAddress(0, 1)].room_temp == 22
    assert statuses[UnitAddress(0, 20)] is None  # unit 21 does not exist: no answer

    # A command carries the whole state; what it does not change is taken from the last read.
    await transport.write(VRF_ID, UnitAddress(0, 1), UnitCommand(setpoint=22))
    assert sim.sent[-1] == (0x201E, 1, 180, bytes.fromhex("01010200020316020300"))
    await transport.write(VRF_ID, UnitAddress(0, 1), UnitCommand(mode=Mode.HEAT, power=Power.ON))
    assert sim.sent[-1][3] == bytes.fromhex("01010201010316010300")
    await transport.write(VRF_ID, UnitAddress(0, 1), UnitCommand(louvre_fan=int(FanSpeed.MEDIUM)))
    assert (sim.units[2].on, sim.units[2].mode, sim.units[2].fan, sim.units[2].setpoint) == (1, 1, 2, 22)
    # A unit never read is read first.
    await transport.write(VRF_ID, UnitAddress(0, 6), UnitCommand(power=Power.ON))
    assert sim.units[7].on == 1 and sim.units[7].mode == 2

    sim.silent = True
    with pytest.raises(VrfNoReply):
        await transport.write(VRF_ID, UnitAddress(0, 1), UnitCommand(power=Power.OFF))
    with pytest.raises(VrfNoReply):
        await transport.read_capabilities(VRF_ID)
    await transport.close()
    assert sim.closes == 1


async def test_bus_connection_is_shared(hass: HomeAssistant, vrf_bus: type[FakeVrfBus]) -> None:
    """A TIS bus entry and a VRF entry on the same port use one socket; the last one closes it."""
    first = await bus.async_acquire(hass, "192.168.1.200", 6000, FakeVrfBus)
    second = await bus.async_acquire(hass, "192.168.1.201", 6000, FakeVrfBus)
    assert first is second and len(vrf_bus.instances) == 1
    await bus.async_release(hass, first)
    assert first.closes == 0
    await bus.async_release(hass, second)
    assert first.closes == 1
    # A connection that was never shared is simply closed.
    loose = FakeVrfBus("x")
    await bus.async_release(hass, loose)
    assert loose.closes == 1


async def test_flow_finds_units_and_entities_work(hass: HomeAssistant, vrf_bus: type[FakeVrfBus]) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "vrf"})
    assert "vrf_tis_bus" in result["menu_options"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "vrf_tis_bus"})
    assert result["step_id"] == "vrf_tis_bus"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.200", "port": 6000, "modules": "1-180"}
    )
    assert result["errors"] == {"modules": "invalid_modules"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.200", "port": 6000, "modules": "1/180"}
    )
    assert result["step_id"] == "vrf_confirm"
    assert result["description_placeholders"]["count"] == "8"
    assert "Gateway 1/180" in result["description_placeholders"]["summary"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "TIS VRF 1/180 via 192.168.1.200"
    assert result["data"]["connection"] == "tis_bus"
    assert result["data"]["gateways"][0]["slave"] == VRF_ID
    assert len(result["data"]["gateways"][0]["units"]) == 8
    await hass.async_block_till_done()

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert entry.state is ConfigEntryState.LOADED
    state = hass.states.get(UNIT)
    assert state.state == "off" and state.attributes["current_temperature"] == 22
    assert state.attributes[ATTR_HVAC_MODES] == ["off", "cool", "heat", "fan_only", "dry"]
    assert state.attributes[ATTR_FAN_MODES] == ["low", "medium", "high"]

    sim = vrf_bus.instances[-1]
    await hass.services.async_call(
        CLIMATE_DOMAIN, "set_hvac_mode", {ATTR_ENTITY_ID: UNIT, ATTR_HVAC_MODE: "cool"}, blocking=True
    )
    await hass.services.async_call(
        CLIMATE_DOMAIN, "set_temperature", {ATTR_ENTITY_ID: UNIT, ATTR_TEMPERATURE: 21}, blocking=True
    )
    await hass.services.async_call(
        CLIMATE_DOMAIN, "set_fan_mode", {ATTR_ENTITY_ID: UNIT, ATTR_FAN_MODE: "high"}, blocking=True
    )
    unit = sim.units[2]
    assert (unit.on, unit.mode, unit.setpoint, unit.fan) == (1, 0, 21, 1)
    assert hass.states.get(UNIT).state == "cool"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert sim.closes == 1 and not hass.data[bus.DATA_BUS]


async def test_silent_module_is_reported(hass: HomeAssistant, vrf_bus: type[FakeVrfBus]) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "vrf"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "vrf_tis_bus"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.200", "port": 6000, "modules": "1/181"}
    )
    assert result["errors"] == {"base": "vrf_gateway_silent"}
    assert result["description_placeholders"]["silent"] == "1/181"


async def test_existing_entry_setup(hass: HomeAssistant, vrf_bus: type[FakeVrfBus]) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"vrf:tis_bus:{VRF_ID}",
        data={
            "kind": "vrf",
            "connection": "tis_bus",
            "host": "192.168.1.200",
            "port": 6000,
            "gateways": [{"slave": VRF_ID, "capabilities": None, "units": ["0-0", "0-1"]}],
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("climate.vrf_unit_1_gateway_1_180").attributes["current_temperature"] == 21


async def test_setup_retries_and_keeps_listed_units(hass: HomeAssistant, vrf_bus: type[FakeVrfBus]) -> None:
    transport = _transport(hass)
    await transport.connect()
    sim = vrf_bus.instances[0]
    # Unit 4 misses its first read (both attempts) but answers the retry; unit 7 never answers.
    sim.drop = {4: tisbus.ATTEMPTS, 7: 1000}
    found, silent = await async_discover(transport, [VRF_ID], [0])
    assert silent == []
    assert found[0].units == [UnitAddress(0, i) for i in range(8)]  # all eight, as the gateway lists them
    assert sim.drop[4] == 0  # unit 4 was read again and answered
    await transport.close()
