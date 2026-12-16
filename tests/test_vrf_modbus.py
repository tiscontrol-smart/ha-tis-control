"""VRF register model and Modbus transport, against the simulated TIS-VRF-AC gateway."""

from __future__ import annotations

from unittest.mock import patch

from pymodbus import FramerType
import pytest

from custom_components.tis_control.vrf import modbus
from custom_components.tis_control.vrf.discovery import async_discover, parse_numbers
from custom_components.tis_control.vrf.modbus import (
    CONNECTION_RTU_OVER_TCP,
    CONNECTION_TCP,
    ModbusVrfTransport,
    ReadBlock,
    plan_reads,
    rtu_frame_bytes,
)
from custom_components.tis_control.vrf.model import (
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
    louvre_fan_word,
)
from custom_components.tis_control.vrf.transport import VrfConnectionError, VrfNoReply
from tests.vrf_simulator import VrfSimulator


def units(text: str) -> list[UnitAddress]:
    """'0-0..0-27' -> the units from 0-0 to 0-27."""
    first, _, last = text.partition("..")
    start, end = UnitAddress.parse(first).number, UnitAddress.parse(last or first).number
    return [UnitAddress.from_number(n) for n in range(start, end + 1)]


async def _transport(sim: VrfSimulator, timeout: float = 0.2) -> ModbusVrfTransport:
    transport = ModbusVrfTransport(CONNECTION_RTU_OVER_TCP, host="127.0.0.1", port=sim.port, timeout=timeout)
    await transport.connect()
    return transport


# ---- what the protocol document says, decoded ----


def test_addresses_follow_the_document() -> None:
    assert UnitAddress(0, 31).status_register == 186
    assert UnitAddress(3, 31).status_register == 762
    assert UnitAddress(1, 0).status_register == 192
    assert UnitAddress(0, 31).control_register == 4124
    assert UnitAddress(3, 31).control_register == 4508
    assert UnitAddress(1, 0).control_register == 4128
    with pytest.raises(ValueError):
        UnitAddress(0, 32)


def test_status_example_from_the_document() -> None:
    """Reply to a read of 6 registers at 192 (unit 1-0): on, 25 degC, cool, high fan, 28 degC room, no fault."""
    status = UnitStatus.decode([0x0001, 0x0019, 0x0001, 0x0001, 0x001C, 0x0000])
    assert status.power and not status.fault
    assert status.setpoint == 25 and status.known_mode is Mode.COOL and status.known_fan is FanSpeed.HIGH
    assert status.room_temp == 28 and status.fault_code == 0 and not status.has_fault
    assert status.present


def test_status_bits() -> None:
    status = UnitStatus.decode([0x0003, 0x0012, 0x0008, 0x4204, 0x0121, 0x0001])
    assert status.power and status.fault and status.has_fault and status.fault_code == 1
    assert status.known_mode is Mode.HEAT and status.known_fan is FanSpeed.LOW
    # 0x42: front-rear vane at position 4, left-right vane at position 2 (the document's own example)
    assert status.louvre == Louvre(up_down=4, left_right=2)
    assert status.master and status.room_temp == 0x21
    assert UnitStatus.decode(status.encode()) == status
    # A mode value the document lists without a control value (0x05 "automatic") is not guessed.
    assert UnitStatus.decode([1, 24, 0x05, 0, 26, 0]).known_mode is None
    assert not UnitStatus.decode([0] * 6).present


def test_capability_example_from_the_document() -> None:
    """Modes 0x0017, fans 0x27, temperatures 0x1E 0x10 (the document's examples)."""
    caps = Capabilities.decode([0x0002, 0x0017, 0x0027, 0x1E10, 0x0004])
    assert caps.brand_name == "Daikin"
    assert set(caps.controllable_modes) == {Mode.COOL, Mode.HEAT, Mode.FAN, Mode.DRY}
    assert set(caps.controllable_fans) == {FanSpeed.LOW, FanSpeed.MEDIUM, FanSpeed.HIGH, FanSpeed.AUTO}
    assert (caps.min_temp, caps.max_temp) == (16, 30)
    assert caps.swing_up_down and not caps.swing_left_right
    # Capability bits are in another order than the mode values: heat is bit 1 here, value 8 there.
    only_heat = Capabilities.decode([1, SupportedModes.HEAT, SupportedFans.HIGH, 0x1E10, 0])
    assert only_heat.controllable_modes == [Mode.HEAT] and only_heat.controllable_fans == [FanSpeed.HIGH]
    # Nonsense limits fall back to 16-30.
    assert Capabilities.decode([1, 1, 1, 0, 0]).min_temp == 16
    assert Capabilities.from_dict(caps.as_dict()) == caps


def test_command_words() -> None:
    assert UnitCommand(power=Power.OFF, mode=Mode.DRY).words() == {0: 2, 2: 2}
    assert louvre_fan_word(Louvre(up_down=3), FanSpeed.MEDIUM) == 0x3002


def test_parse_numbers() -> None:
    assert parse_numbers("1, 2, 5-7", 1, 247) == [1, 2, 5, 6, 7]
    assert parse_numbers("4;3", 1, 247) == [3, 4]
    for bad in ("", "0", "248", "x", "5-3"):
        with pytest.raises(ValueError):
            parse_numbers(bad, 1, 247)


# ---- read planning ----


def test_consecutive_units_are_read_together() -> None:
    assert plan_reads(units("0-0..0-27")) == [ReadBlock(0, 20), ReadBlock(20, 8)]
    # A full system is 192 registers: two reads (Modbus allows 125 registers a read).
    assert len(plan_reads(units("0-0..0-31"))) == 2
    # Small holes are read along; big ones split the read.
    assert plan_reads([UnitAddress(0, 0), UnitAddress(0, 4)]) == [ReadBlock(0, 5)]
    assert plan_reads([UnitAddress(0, 0), UnitAddress(0, 6)]) == [ReadBlock(0, 1), ReadBlock(6, 1)]
    # Systems follow each other in the table: 1-0 comes right after 0-31.
    assert plan_reads([UnitAddress(0, 31), UnitAddress(1, 0)]) == [ReadBlock(31, 2)]
    assert all(block.registers <= 125 for block in plan_reads(units("0-0..3-31")))


# ---- over the wire, against the simulator ----


async def test_frames_match_the_document(vrf_sim: VrfSimulator) -> None:
    """The bytes we send are the document's own example frames (CRC included)."""
    vrf_sim.add_gateway(1, units("0-0..1-0"))
    transport = await _transport(vrf_sim)
    try:
        await transport.write(1, UnitAddress(0, 0), UnitCommand(power=Power.ON))
        await transport.write(1, UnitAddress(0, 0), UnitCommand(setpoint=0x13))
        await transport.write(1, UnitAddress(0, 0), UnitCommand(mode=Mode.HEAT))
        await transport.write(1, UnitAddress(0, 0), UnitCommand(louvre_fan=louvre_fan_word(Louvre(), FanSpeed.LOW)))
        await transport.read_units(1, [UnitAddress(1, 0)])
    finally:
        await transport.close()
    assert [frame.hex(" ").upper() for frame in vrf_sim.frames] == [
        "01 06 0F A0 00 01 4B 3C",
        "01 06 0F A1 00 13 9A F1",
        "01 06 0F A2 00 08 2A FA",
        "01 06 0F A3 00 04 7B 3F",
        "01 03 00 C0 00 06 C5 F4",
    ]


async def test_read_write_and_capabilities(vrf_sim: VrfSimulator) -> None:
    vrf_sim.add_gateway(1, units("0-0..0-3"))
    unit = vrf_sim.unit(1, "0-2")
    unit.power, unit.setpoint, unit.mode, unit.fan, unit.louvre, unit.room_temp = True, 22, 0x08, 0x02, 0x13, 19
    transport = await _transport(vrf_sim)
    try:
        caps = await transport.read_capabilities(1)
        assert caps.brand_name == "Simulator" and caps.swing_left_right
        status = (await transport.read_units(1, [UnitAddress(0, 2)]))[UnitAddress(0, 2)]
        assert status is not None
        assert (status.power, status.setpoint, status.known_mode, status.known_fan, status.room_temp) == (
            True, 22, Mode.HEAT, FanSpeed.MEDIUM, 19,
        )
        assert status.louvre == Louvre(up_down=1, left_right=3)

        # Power last: the unit starts in the mode it was given.
        await transport.write(1, UnitAddress(0, 1), UnitCommand(power=Power.ON, mode=Mode.DRY, setpoint=20))
        assert [(r.function, r.address) for r in vrf_sim.requests[-3:]] == [(6, 4006), (6, 4005), (6, 4004)]
        sim_unit = vrf_sim.unit(1, "0-1")
        assert (sim_unit.power, sim_unit.mode, sim_unit.setpoint) == (True, 0x02, 20)
        await transport.write(1, UnitAddress(0, 1), UnitCommand(power=Power.OFF))
        assert not sim_unit.power
    finally:
        await transport.close()


async def test_modbus_tcp_framing(socket_enabled: None) -> None:
    sim = VrfSimulator(FramerType.SOCKET)
    sim.add_gateway(3, units("2-5"))
    await sim.start()
    transport = ModbusVrfTransport(CONNECTION_TCP, host="127.0.0.1", port=sim.port, timeout=0.2)
    try:
        await transport.connect()
        assert (await transport.read_units(3, [UnitAddress(2, 5)]))[UnitAddress(2, 5)] is not None
    finally:
        await transport.close()
        await sim.stop()


async def test_lost_reply_is_asked_again(vrf_sim: VrfSimulator) -> None:
    vrf_sim.add_gateway(1, units("0-0..0-27"))
    transport = await _transport(vrf_sim)
    try:
        vrf_sim.drop_requests = 1
        result = await transport.read_units(1, units("0-0..0-27"))
        assert all(status is not None for status in result.values())
        assert transport.lost_replies == 1 and vrf_sim.dropped == 1

        # Lost twice in a row: that read's units come back as None, the other read still counts.
        vrf_sim.drop_requests = 2
        result = await transport.read_units(1, units("0-0..0-27"))
        assert [u for u, s in result.items() if s is None] == units("0-0..0-19")
        assert all(result[u] is not None for u in units("0-20..0-27"))

        # A lost write confirmation is sent again.
        vrf_sim.drop_requests = 1
        await transport.write(1, UnitAddress(0, 3), UnitCommand(setpoint=27))
        assert vrf_sim.unit(1, "0-3").setpoint == 27
        vrf_sim.drop_requests = 2
        with pytest.raises(VrfNoReply):
            await transport.write(1, UnitAddress(0, 3), UnitCommand(setpoint=18))
    finally:
        await transport.close()


async def test_missing_gateway_and_closed_line(vrf_sim: VrfSimulator) -> None:
    vrf_sim.add_gateway(1, units("0-0"))
    transport = await _transport(vrf_sim)
    try:
        with pytest.raises(VrfNoReply):
            await transport.read_capabilities(9)
        # A table address the gateway does not have is refused, not waited for.
        with pytest.raises(VrfNoReply):
            await transport._read(1, 9000, 1)  # noqa: SLF001
    finally:
        await transport.close()
    nothing = ModbusVrfTransport(CONNECTION_RTU_OVER_TCP, host="127.0.0.1", port=1, timeout=0.2)
    with pytest.raises(VrfConnectionError):
        await nothing.connect()
    with pytest.raises(ValueError):
        ModbusVrfTransport(modbus.CONNECTION_SERIAL)


async def test_discovery_finds_the_units_present(vrf_sim: VrfSimulator) -> None:
    present = [UnitAddress(0, 0), UnitAddress(0, 1), UnitAddress(0, 9), UnitAddress(1, 31)]
    vrf_sim.add_gateway(1, present)
    vrf_sim.add_gateway(2, units("2-0..2-31"))
    transport = await _transport(vrf_sim)
    try:
        found, silent = await async_discover(transport, [1, 2, 4], [0, 1, 2])
    finally:
        await transport.close()
    assert silent == [4]
    assert [g.gateway for g in found] == [1, 2]
    assert found[0].units == present
    assert found[1].units == units("2-0..2-31")


async def test_a_full_line_fits_the_poll_interval(vrf_sim: VrfSimulator) -> None:
    """Four gateways with a full system of 32 units each: one cycle is 8 reads, under 2 s at 9600 8E1."""
    for gateway in range(1, 5):
        vrf_sim.add_gateway(gateway, units(f"{gateway - 1}-0..{gateway - 1}-31"))
    transport = await _transport(vrf_sim)
    try:
        for gateway in range(1, 5):
            result = await transport.read_units(gateway, units(f"{gateway - 1}-0..{gateway - 1}-31"))
            assert all(status is not None for status in result.values())
    finally:
        await transport.close()
    assert len(vrf_sim.requests) == 8
    assert all(r.function == 3 and r.count <= 125 for r in vrf_sim.requests)
    blocks = [ReadBlock(r.address // 6, r.count // 6) for r in vrf_sim.requests]
    assert rtu_frame_bytes(blocks) == vrf_sim.line_bytes()
    # 128 units x 12 bytes + 8 x 13 bytes of framing = 1640 bytes = 1.9 s at 9600 8E1, of a 10 s cycle.
    assert vrf_sim.line_seconds(9600) < 2.0


async def test_reconnects_after_the_line_drops(vrf_sim: VrfSimulator) -> None:
    vrf_sim.add_gateway(1, units("0-0"))
    transport = await _transport(vrf_sim)
    try:
        await transport.close()
        with patch.object(modbus, "READ_ATTEMPTS", 1):
            assert (await transport.read_units(1, [UnitAddress(0, 0)]))[UnitAddress(0, 0)] is not None
    finally:
        await transport.close()


def test_special_flags() -> None:
    caps = Capabilities.decode([1, 1, 1, 0x1E10, SpecialFeatures.SWING_LEFT_RIGHT])
    assert caps.swing_left_right and not caps.swing_up_down


async def test_serial_line_settings() -> None:
    """A bench TIS-VRF-AC ships its Modbus port at 9600 8E1 (the document says 8N1): even is the default."""
    line = modbus.transport_from_config({"connection": "serial", "serial_port": "/dev/ttyUSB0"})
    params = line._client.comm_params  # noqa: SLF001
    assert (params.baudrate, params.bytesize, params.parity, params.stopbits) == (9600, 8, "E", 1)
    assert line.name == "/dev/ttyUSB0 @ 9600 8E1"
    line = modbus.transport_from_config(
        {"connection": "serial", "serial_port": "/dev/ttyUSB1", "baudrate": 19200, "parity": "none"}
    )
    params = line._client.comm_params  # noqa: SLF001
    assert (params.baudrate, params.parity) == (19200, "N")
    with pytest.raises(ValueError):
        modbus.transport_from_config({"connection": "serial", "serial_port": "/dev/ttyUSB0", "parity": "E"})


async def test_units_starting_at_outdoor_address_1(vrf_sim: VrfSimulator) -> None:
    """The bench gateway's simulator mode lists its 8 units as 1-0..1-7: nothing may assume 0-0 comes first."""
    vrf_sim.add_gateway(1, units("1-0..1-7"))
    transport = await _transport(vrf_sim)
    try:
        found, silent = await async_discover(transport, [1], parse_numbers("0-7", 0, 20))
    finally:
        await transport.close()
    assert silent == [] and found[0].units == units("1-0..1-7")
    assert UnitAddress(1, 0).status_register == 192
    assert plan_reads(found[0].units) == [ReadBlock(32, 8)]
