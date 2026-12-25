"""Products beyond dimmers, relays and HVAC modules. Replies marked LIVE were captured from real modules."""

from __future__ import annotations

from datetime import timedelta
import struct

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from tis_smartbus import DiscoveredDevice, lookup

from custom_components.tis_control import appliances, bus_sensors, hvac, products
from custom_components.tis_control.const import CONF_DEVICES, DOMAIN
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PORT, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

RCU_NO_PAIRS = "0000" + "1e" * 10  # LIVE, RCU-20R20Z-IP
RCU_PAIRS = "00181e1e1e0f121e1e1e1414"  # LIVE, another one: channels 7-8 and 9-10 are curtains
AC_COOLING = "01180001171a001a1500"  # on, cool 24, fan auto, room 23, heat 26, auto 26, dry 21


def _floats(*values: float) -> str:
    return struct.pack(f">{len(values)}f", *values).hex()


def _outputs(code: int, **answers: object) -> products.Outputs:
    return products.outputs(lookup(code), products.Answers(**answers))


# ---- which outputs a module offers ----


@pytest.mark.parametrize(
    ("mode", "relays", "curtains"),
    [
        (1, (1, 2, 3), ()),
        (4, (3,), ((2, 1),)),
        (0, (), ()), (2, (), ()), (5, (), ()), (99, (), ()), (None, (), ()),
        (13, (), ()),  # two curtains do not fit on three relays
        (15, (), ()),  # on a thermostat this number means a thermostat, not three curtains
    ],
)
def test_relays_of_a_panel_follow_its_mode(mode, relays, curtains) -> None:
    used = _outputs(0x8053, levels=[0, 0, 0], mode=mode)
    assert (used.relays, used.curtains) == (relays, curtains)


def test_thermostat_relays_are_never_free_switches() -> None:
    for code in (0x8027, 0x8028, 0x8029, 0x8044, 0x812C):
        for mode in (0, 2, 5, 15, 16, 17, 18, 19):
            assert _outputs(code, levels=[0] * 5, mode=mode) == products.Outputs()


def test_many_relay_module_modes() -> None:
    six = [0] * 6
    assert _outputs(0x801A, levels=six, mode=13) == products.Outputs(relays=(5, 6), curtains=((2, 1), (4, 3)))
    assert _outputs(0x801A, levels=six, mode=15).curtains == ((2, 1), (4, 3), (6, 5))
    assert _outputs(0x8150, levels=[0] * 9, mode=20) == products.Outputs(
        relays=(9,), curtains=((2, 1), (4, 3), (6, 5), (8, 7))
    )


def test_dimmers_beside_relays_do_not_depend_on_the_mode() -> None:
    assert _outputs(0x80D2, levels=[0] * 5, mode=1) == products.Outputs(relays=(1, 2, 3), dimmers=(4, 5))
    assert _outputs(0x80D2, levels=[0] * 5, mode=2) == products.Outputs(dimmers=(4, 5))
    assert _outputs(0x8154, levels=[0] * 7, mode=1).dimmers == (4, 5, 6, 7)


def test_dali_modules() -> None:
    lamps = [0] * 3 + [255] * 61  # three lamps found, the other addresses empty
    used = _outputs(0x814E, levels=lamps + [0] * 14, paired=frozenset({1}))
    assert used.dimmers == (1, 2, 3)
    assert used.relays == (71, 72, 75, 76, 77, 78) and used.curtains == ((74, 73),)
    # The same panel with older firmware has its relays first; with newer firmware behind the lamps.
    assert _outputs(0x80D1, levels=[0] * 3, mode=1) == products.Outputs(relays=(1, 2, 3))
    assert _outputs(0x80D1, levels=lamps + [0] * 9, mode=4) == products.Outputs(
        relays=(73,), dimmers=(1, 2, 3), curtains=((72, 71),)
    )


def test_silent_modules() -> None:
    assert _outputs(0x8053, mode=1) == products.Outputs()  # a panel has to answer
    assert _outputs(0x0258).dimmers == (1, 2, 3, 4, 5, 6)  # a dimmer is offered as before


def test_pairs_of_a_relay_module() -> None:
    rcu, relay = products.PROFILES[0x802D], products.PROFILES[0x01A8]
    assert products.decode_pairs(bytes.fromhex(RCU_NO_PAIRS), rcu) == frozenset()
    assert products.decode_pairs(bytes.fromhex(RCU_PAIRS), rcu) == {3, 4}
    assert products.decode_pairs(b"\x02\x1e\x1e", relay) == {1}
    assert products.decode_pairs(b"", relay) == frozenset()
    used = _outputs(0x802D, levels=[0] * 20, paired=frozenset({3, 4}))
    assert used.curtains == ((8, 7), (10, 9)) and not {7, 8, 9, 10} & set(used.relays) and len(used.relays) == 16


def test_model_names() -> None:
    assert products.model_of(lookup(0x0077)) == hvac.MODEL  # the hub recognises HVAC modules by it
    assert products.model_of(lookup(0x8145)) == "TIS-AIR-PURIFIER"
    assert all(products.model_of(lookup(code)).isascii() for code in range(0x10000))


# ---- replies ----


def test_decode_new_sensors() -> None:
    decode = lambda op, text: bus_sensors.decode(op, bytes.fromhex(text))  # noqa: E731
    assert decode(0xE3E8, "0017") == {"temperature": 23}
    assert decode(0xE3E8, "0017fbae18") == {"temperature_1": 23, "temperature_2": -5, "temperature_4": 24}
    assert decode(0xE3E8, "0148") == {"temperature": 22.2}
    assert decode(0x2011, "01f8" + _floats(230.5, 1.25, 288)) == {"voltage": 230.5, "current": 1.25, "power": 288}
    assert decode(0x2011, "03f8" + _floats(1234.5)) == {"energy": 1234.5}
    assert decode(0x2011, "01f8" + _floats(3e38, float("nan"), 5)) == {"power": 5}
    weather = "0400f8" + "03" + _floats(-3.5) + "37" + _floats(4.2) + "00" * 10 + "06"
    assert decode(0x2021, weather) == {
        "wind_direction": 22.5, "temperature": -3.5, "humidity": 55, "wind_speed": 4.2, "uv_index": 6,
    }
    assert decode(0x2021, weather.replace("f803", "f881", 1))["wind_direction"] == 337.5
    assert decode(0x2021, "10f802") == {"wind_unit": 2}
    health = bytearray(34)
    health[0], health[2], health[13], health[14], health[31], health[32] = 0x14, 0xF8, 22, 55, 2, 9
    assert bus_sensors.decode(0x2025, bytes(health)) == {"temperature": 22, "humidity": 55, "co2_level": 2}


def test_decode_floor() -> None:
    assert appliances.decode_floor(bytes.fromhex("0015010216181a1c"), 0) == {
        "floor_0_fahrenheit": False, "floor_0_power": True, "floor_0_target": 24, "floor_0_room": 21,
    }
    assert appliances.decode_floor(bytes.fromhex("030015000116181a1c"), 3)["floor_3_target"] == 22
    assert appliances.decode_floor(bytes.fromhex("020015000116181a1c"), 3) == {}  # another zone's
    assert appliances.decode_floor(bytes.fromhex("0015010916181a1c"), 0) == {}


def test_thermostat_limits_without_header() -> None:
    limits = hvac.decode_limits(hvac.LIMITS_REPLY, bytes.fromhex("121e101a10201a1a00"))
    assert list(limits.values()) == [(18, 30), (16, 26), (16, 32)]


# ---- in Home Assistant ----


async def _configure(hass: HomeAssistant):
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "gateway"})
    result = await flow.async_configure(result["flow_id"], {CONF_HOST: "192.168.1.50", CONF_PORT: 6000})
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "discovered"})
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    return result["result"]


async def _call(hass: HomeAssistant, service: str, entity: str, **data: object) -> None:
    domain, name = service.split(".")
    await hass.services.async_call(domain, name, {"entity_id": entity, **data}, blocking=True)


def _site(fake, code: int, name: str, replies: dict, levels: list[int] | None = None) -> None:
    fake.modules = [DiscoveredDevice(1, 20, lookup(code), name)]
    fake.sensor_types = {(1, 20): code}
    fake.sensor_replies = {((1, 20), *key) if isinstance(key, tuple) else ((1, 20), key): v for key, v in replies.items()}
    fake.module_levels = {(1, 20): levels} if levels is not None else {}


async def test_every_product_in_the_table_can_be_set_up(hass: HomeAssistant, fake_gateway) -> None:
    """Silent modules of every known type: none of them may break the setup, and no relay may be guessed."""
    fake_gateway.modules = [
        DiscoveredDevice(1 + n // 200, 1 + n % 200, lookup(code), "") for n, code in enumerate(products.PROFILES)
    ]
    entry = await _configure(hass)
    by_address = {m.address: m for m in fake_gateway.modules}
    for spec in entry.data[CONF_DEVICES]:
        if spec["type"] == "switch":
            assert not products.profile_of(by_address[(spec["subnet"], spec["device"])].device_type).reads_mode


async def test_relay_pair_of_an_rcu_is_a_curtain(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x802D, "Hall", {0xDC23: RCU_PAIRS}, [0] * 20)
    entry = await _configure(hass)
    kinds = [d["type"] for d in entry.data[CONF_DEVICES]]
    assert kinds.count("switch") == 16 and kinds.count("cover") == 2
    assert hass.states.get("switch.hall_channel_7") is None
    gw, curtain = fake_gateway.instances[-1], "cover.hall_curtain_7_8"
    await _call(hass, "cover.open_cover", curtain)
    assert gw.sent[-2:] == [("channel", 1, 20, 7, 0, 0), ("channel", 1, 20, 8, 100, 0)]
    assert hass.states.get(curtain).state == "opening"
    await _call(hass, "cover.close_cover", curtain)
    assert gw.sent[-2:] == [("channel", 1, 20, 8, 0, 0), ("channel", 1, 20, 7, 100, 0)]
    assert hass.states.get(curtain).state == "closing"
    gw.push((1, 20), 0x0032, bytes([7, 0xF8, 0]))  # the module's own timer ends the run
    await hass.async_block_till_done()
    assert hass.states.get(curtain).state == "closed"
    await _call(hass, "cover.stop_cover", curtain)
    assert hass.states.get(curtain).state == "unknown"
    assert gw.levels[(1, 20)] == [0] * 20


async def test_curtain_does_not_start_when_the_other_relay_may_be_on(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x802D, "Hall", {0xDC23: RCU_PAIRS}, [0] * 20)
    await _configure(hass)
    fake_gateway.lose_commands = 3
    with pytest.raises(HomeAssistantError):
        await _call(hass, "cover.open_cover", "cover.hall_curtain_7_8")
    assert {(c[3], c[4]) for c in fake_gateway.instances[-1].sent} == {(7, 0)}


async def test_panel_with_lights(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x8053, "Kitchen", {0xA10D: "01", 0xE3E7: "0017"}, [0, 100, 0])
    await _configure(hass)
    assert hass.states.get("switch.kitchen_channel_2").state == STATE_ON
    assert hass.states.get("sensor.kitchen_temperature").state == "23"
    await _call(hass, "switch.turn_on", "switch.kitchen_channel_3")
    assert hass.states.get("switch.kitchen_channel_3").state == STATE_ON


def _thermostat(gw, address, content: bytes) -> None:
    """Plays a thermostat that keeps the state it is sent."""
    power, cool, mode, _, heat, auto, dry, _ = content
    status = bytes([power, cool, mode, 1, 23, heat, 0, auto, dry, 0]).hex()
    gw.replies[(address, hvac.STATUS)] = status
    gw.replies[(address, hvac.SET)] = "f8" + status


async def test_thermostat_panel(hass: HomeAssistant, fake_gateway) -> None:
    _site(
        fake_gateway, 0x806C, "Bedroom",
        {0xA10D: "02", 0xE0EC: AC_COOLING, 0xA13E: "f80f23", 0x1944: "0015010216181a1c", 0xE3D8: "1400"},
        [0, 0, 0],
    )
    entry = await _configure(hass)
    assert not [d for d in entry.data[CONF_DEVICES] if d["type"] in ("switch", "cover")]
    ac, floor = "climate.bedroom_air_conditioner", "climate.bedroom_floor_heating"
    state = hass.states.get(ac)
    assert state.state == "cool" and state.attributes["temperature"] == 24
    assert state.attributes["current_temperature"] == 23 and "dry" in state.attributes["hvac_modes"]
    gw = fake_gateway.instances[-1]
    gw.on_request = lambda op, address, content: _thermostat(gw, address, content) if op == hvac.SET else None
    await _call(hass, "climate.set_hvac_mode", ac, hvac_mode="dry")
    assert hass.states.get(ac).state == "dry" and hass.states.get(ac).attributes["temperature"] == 21
    await _call(hass, "climate.set_temperature", ac, temperature=19)
    assert hass.states.get(ac).attributes["temperature"] == 19
    assert [r for r in gw.requests if r[0] == hvac.SET][-1][3] == bytes.fromhex("011840011a1a1300")
    assert not [r for r in gw.requests if r[0] == hvac.OPTION]  # only HVAC modules have Stand Alone

    state = hass.states.get(floor)
    assert state.state == "heat" and state.attributes["temperature"] == 24
    assert (state.attributes["min_temp"], state.attributes["max_temp"]) == (15, 35)
    gw.replies[((1, 20), 0x1944)] = "0015000216191a1c"
    await _call(hass, "climate.set_temperature", floor, temperature=25)
    assert (0xE3D8, 1, 20, bytes.fromhex("1819000001")) in gw.requests
    await _call(hass, "climate.turn_off", floor)
    assert (0xE3D8, 1, 20, bytes.fromhex("1400000001")) in gw.requests
    assert hass.states.get(floor).state == STATE_OFF and hass.states.get(floor).attributes["temperature"] == 25


async def test_valve_controller_zones(hass: HomeAssistant, fake_gateway) -> None:
    replies = {(0xA13E, b""): "f80f23", (0x1944, b""): "0015010216181a1c", 0xE3D8: "2e03"}
    for zone in range(1, 6):
        replies[(0xA13E, bytes([zone]))] = f"{zone:02x}f80f23"
        replies[(0x1944, bytes([zone]))] = f"{zone:02x}00150001{20 + zone:02x}181a1c"
    _site(fake_gateway, 0x801D, "Valves", replies)
    await _configure(hass)
    states = [hass.states.get(f"climate.valves_floor_heating_{n}") for n in range(1, 7)]
    assert [s.attributes["temperature"] for s in states] == [24, 21, 22, 23, 24, 25]
    await _call(hass, "climate.turn_on", "climate.valves_floor_heating_3")
    assert (0xE3D8, 1, 20, bytes.fromhex("2e030301")) in fake_gateway.instances[-1].requests


async def test_motors(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x8010, "Blind", {})
    await _configure(hass)
    gw = fake_gateway.instances[-1]
    for service, content in (("open", "0101000001"), ("stop", "0100000002"), ("close", "0102000003")):
        await _call(hass, f"cover.{service}_cover", "cover.blind_motor")
        assert gw.sent[-1] == ("raw", 0xE3E0, 1, 20, content)
    assert hass.states.get("cover.blind_motor").state == "closed"


async def test_motor_with_position(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x807C, "Curtain", {}, [40])
    await _configure(hass)
    assert hass.states.get("cover.curtain_motor").attributes["current_position"] == 40
    await _call(hass, "cover.set_cover_position", "cover.curtain_motor", position=70)
    assert fake_gateway.instances[-1].sent[-1] == ("channel", 1, 20, 1, 70, 0)
    assert hass.states.get("cover.curtain_motor").attributes["current_position"] == 70


PURIFIER = bytes([0x16, 0xA8, 1, 3, 3, 1, 0, 0, 0, 200, 0, 0, 0, 35, 88, 0, 9, 0, 0])
DRYER = bytes([0x16, 0x03, 1, 3, 0, 0, 2, 0, 64, 0, 2])


def _machine(gw, state: bytes, positions: dict[int, int]):
    """Plays a machine: a [17, function, value] command changes one byte of its state."""
    current = bytearray(state)

    def answer(opcode: int, address: tuple[int, int], content: bytes) -> None:
        if content[0] == 0x17:
            current[positions[content[1]]] = content[2]
            gw.replies[(address, opcode)] = bytes([0x17, content[1], 0xF8]).hex()
        elif content[0] == 0x16:
            gw.replies[(address, opcode)] = bytes(current).hex()

    return answer


async def test_air_purifier(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x8145, "Office air", {0x2024: PURIFIER.hex()})
    await _configure(hass)
    fan = "fan.office_air_air_purifier"
    state = hass.states.get(fan)
    assert state.state == STATE_ON
    assert state.attributes["percentage"] == 50 and state.attributes["preset_mode"] == "manual"
    assert hass.states.get("sensor.office_air_pm2_5").state == "35"
    assert hass.states.get("sensor.office_air_filter_life").state == "88"
    assert hass.states.get("switch.office_air_ioniser").state == STATE_ON
    gw = fake_gateway.instances[-1]
    gw.on_request = _machine(gw, PURIFIER, {1: 2, 3: 3, 4: 4, 6: 5, 8: 6})
    await _call(hass, "fan.set_preset_mode", fan, preset_mode="sleep")
    assert hass.states.get(fan).attributes["preset_mode"] == "sleep"
    await _call(hass, "fan.set_percentage", fan, percentage=100)
    assert hass.states.get(fan).attributes["percentage"] == 100
    assert hass.states.get(fan).attributes["preset_mode"] == "manual"
    await _call(hass, "switch.turn_on", "switch.office_air_uv_light")
    assert hass.states.get("switch.office_air_uv_light").state == STATE_ON
    await _call(hass, "fan.turn_off", fan)
    assert hass.states.get(fan).state == STATE_OFF


async def test_machine_that_refuses(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x8145, "Office air", {0x2024: PURIFIER.hex()})
    await _configure(hass)
    fake_gateway.instances[-1].replies[((1, 20), 0x2024)] = "1701f5"
    with pytest.raises(HomeAssistantError):
        await _call(hass, "fan.turn_off", "fan.office_air_air_purifier")
    assert hass.states.get("fan.office_air_air_purifier").state == STATE_ON


async def test_dehumidifier(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x8147, "Cellar", {0x2024: DRYER.hex()})
    await _configure(hass)
    dryer = "humidifier.cellar_dehumidifier"
    state = hass.states.get(dryer)
    assert state.state == STATE_ON and state.attributes["humidity"] == 50 and state.attributes["mode"] == "auto"
    assert state.attributes["current_humidity"] == 64
    assert hass.states.get("binary_sensor.cellar_tank_full").state == STATE_ON
    gw = fake_gateway.instances[-1]
    gw.on_request = _machine(gw, DRYER, {1: 2, 3: 6, 5: 3, 0x0A: 5, 0x10: 7})
    await _call(hass, "humidifier.set_humidity", dryer, humidity=58)
    assert hass.states.get(dryer).attributes["humidity"] == 60
    await _call(hass, "humidifier.set_mode", dryer, mode="sleep")
    assert hass.states.get(dryer).attributes["mode"] == "sleep"


async def test_meter_and_weather(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x8060, "Meter", {
        (0x2010, b"\x01"): "01f8" + _floats(231, 2, 440), (0x2010, b"\x03"): "03f8" + _floats(99.5),
    })
    fake_gateway.modules.append(DiscoveredDevice(1, 21, lookup(0x8057), "Roof"))
    fake_gateway.sensor_replies |= {
        ((1, 21), 0x2020, b"\x04\x00"): "0400f804" + _floats(31.5) + "28" + _floats(10) + "00" * 11,
        ((1, 21), 0x2020, b"\x10\x00"): "10f802",
    }
    await _configure(hass)
    assert hass.states.get("sensor.meter_power").state == "440.0"
    energy = hass.states.get("sensor.meter_energy")
    assert energy.state == "99.5" and energy.attributes["state_class"] == "total_increasing"
    assert hass.states.get("sensor.roof_temperature").state == "31.5"
    assert hass.states.get("sensor.roof_wind_direction").state == "90.0"
    assert float(hass.states.get("sensor.roof_wind_speed").state) == 10
    assert hass.states.get("sensor.roof_wind_speed").attributes["unit_of_measurement"] == "km/h"
    fake_gateway.instances[-1].replies.clear()
    for poll in (1, 2, 3):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11 * poll))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.meter_power").state == STATE_UNAVAILABLE


async def test_infrared_ac_control(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x8038, "Showroom", {0xE0EC: "001a0001171a001a1a00"})  # LIVE, BUS-ES-IR
    await _configure(hass)
    assert hass.states.get("climate.showroom_air_conditioner").state == STATE_OFF
    assert hass.states.get("sensor.showroom_temperature").state == "23"
