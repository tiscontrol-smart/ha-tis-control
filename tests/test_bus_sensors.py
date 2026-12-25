"""Sensors and dry contacts on the TIS bus. Replies marked LIVE were captured from real modules."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from tis_smartbus import DiscoveredDevice, lookup

from custom_components.tis_control import bus_sensors
from custom_components.tis_control.const import CONF_DEVICES, DOMAIN
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PORT, STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

MULTI = "0000000000010807"  # LIVE, 10-function sensor
MOVING, STILL = "0202020000010010", "020202000000000a"  # LIVE, its announcements while someone walked by
TEMPERATURE = "0016"  # LIVE, same sensor: 22 C
ROOM = "001a0001171a001a1a00"  # LIVE, BUS-ES-IR climate status: room 23 C
RCU_INPUTS = "f814" + "0202020102020202020202020202020202020202" + "00" + "01" * 19  # LIVE, RCU 20 inputs
MMV2 = "0402020304" + "01010101"  # LIVE, motion/occupancy sensor announcement


def _decode(opcode: int, content: str) -> dict:
    return bus_sensors.decode(opcode, bytes.fromhex(content))


def test_decode_live_replies() -> None:
    assert _decode(0xDB01, MULTI) == {"input_1": False, "input_2": False, "motion": False}
    assert _decode(0xDB01, "0000000100013b3c")["motion"] is True  # LIVE, someone walking by
    assert _decode(0xDC01, TEMPERATURE) == {"temperature": 22}
    assert _decode(0xE0ED, ROOM) == {"temperature": 23}
    assert _decode(0xE3E5, "001c") == {"temperature": 28}
    inputs = _decode(0x012D, RCU_INPUTS)
    assert len(inputs) == 40
    assert inputs["input_1"] is True and inputs["input_2"] is False
    assert [n for n in range(1, 21) if inputs[f"input_{n}_nc"]] == [4]
    assert _decode(0xDC22, MMV2) == {
        "input_1": False, "input_1_nc": False, "input_2": False, "input_2_nc": False,
        "motion": True, "occupancy": True,
    }


def test_decode_documented_replies() -> None:
    assert _decode(0xDB01, "0100000100000000") == {"input_1": True, "input_2": False, "motion": True}
    assert _decode(0x02CA, "020100010001012c") == {
        "input_1": True, "input_1_nc": True, "input_2": False, "input_2_nc": False,
        "motion": True, "illuminance": 300,
    }
    assert _decode(0xDC01, "0148") == {"temperature": 22.2}  # 72 F
    health = bytearray(34)
    health[0], health[2], health[13], health[14] = 0x14, 0xF8, 22, 55
    assert bus_sensors.decode(0x2025, bytes(health)) == {"temperature": 22, "humidity": 55}


@pytest.mark.parametrize(
    ("opcode", "content"),
    [
        (0x012D, "f5"), (0x012D, "f814"), (0x012D, "f802020201"), (0xDC22, ""), (0xDC22, "00"),
        (0xDC01, "05"), (0xDC01, "0916"), (0xDB01, "0000"), (0xE3E5, "00ae"),
        (0xE0ED, "001a0001ae1a001a1a00"), (0x2025, "8e200801"), (0x0034, "06640000"),
    ],
)
def test_decode_refuses_what_it_cannot_read(opcode: int, content: str) -> None:
    assert _decode(opcode, content) == {}


def test_reads_for_module_types() -> None:
    assert bus_sensors.reads_for(lookup(0x0258)) == ()  # dimmer
    assert bus_sensors.reads_for(lookup(0x802D)) == ("inputs",)  # RCU
    assert "multi" in bus_sensors.reads_for(lookup(0x0135))
    assert "room" in bus_sensors.reads_for(lookup(0x8038))


@pytest.fixture
def sensor_site(fake_gateway):
    fake_gateway.modules = [
        *fake_gateway.modules,
        DiscoveredDevice(4, 57, lookup(0x8038), "Showroom"),
        DiscoveredDevice(4, 102, lookup(0x0135), "Office sensor"),
    ]
    fake_gateway.sensor_replies = {
        ((4, 102), 0xDB00): MULTI,
        ((4, 102), 0xDC00): TEMPERATURE,
        ((4, 57), 0xE0EC): ROOM,
        ((4, 200), 0x012C): RCU_INPUTS,
    }
    return fake_gateway


async def _configure(hass: HomeAssistant) -> MockConfigEntry:
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "gateway"})
    result = await flow.async_configure(result["flow_id"], {CONF_HOST: "192.168.1.50", CONF_PORT: 6000})
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "discovered"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    return result["result"]


async def test_setup_finds_sensors_and_shows_them(hass: HomeAssistant, sensor_site) -> None:
    entry = await _configure(hass)
    ids = {d["id"] for d in entry.data[CONF_DEVICES] if "field" in d}
    assert ids == {
        "4_102_input_1", "4_102_input_2", "4_102_motion", "4_102_illuminance", "4_102_temperature", "4_57_temperature",
        *(f"4_200_input_{n}" for n in range(1, 21)),
    }
    temperature = hass.states.get("sensor.office_sensor_temperature")
    assert temperature.state == "22" and temperature.attributes["unit_of_measurement"] == "°C"
    assert hass.states.get("sensor.showroom_temperature").state == "23"
    motion = hass.states.get("binary_sensor.office_sensor_motion")
    assert motion.state == STATE_OFF and motion.attributes["device_class"] == "motion"
    first = hass.states.get("binary_sensor.plant_room_rcu_input_1")
    assert first.state == STATE_ON and first.attributes["contact"] == "closed"
    assert hass.states.get("binary_sensor.plant_room_rcu_input_2").state == STATE_OFF
    # input 4 is set as normally closed, so an open contact is the active state
    fourth = hass.states.get("binary_sensor.plant_room_rcu_input_4")
    assert fourth.state == STATE_ON and fourth.attributes["contact"] == "open"


async def test_announcements_and_polls_update(hass: HomeAssistant, sensor_site) -> None:
    await _configure(hass)
    gw = sensor_site.instances[-1]
    gw.push((4, 102), 0x02CA, bytes.fromhex("0200000000010050"))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.office_sensor_motion").state == STATE_ON

    gw.replies[((4, 200), 0x012C)] = RCU_INPUTS[:-2] + "00"  # input 20 closes, with no announcement
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("binary_sensor.plant_room_rcu_input_20").state == STATE_ON


async def test_silent_sensor_is_unavailable_after_two_polls(hass: HomeAssistant, sensor_site) -> None:
    await _configure(hass)
    gw = sensor_site.instances[-1]
    reply = gw.replies.pop(((4, 102), 0xDC00))
    expected = ["22", STATE_UNAVAILABLE, STATE_UNAVAILABLE]
    for poll, state in enumerate(expected, 1):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11 * poll))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get("sensor.office_sensor_temperature").state == state
    # its other read still answers
    assert hass.states.get("binary_sensor.office_sensor_motion").state == STATE_OFF
    gw.replies[((4, 102), 0xDC00)] = reply
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=55))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.office_sensor_temperature").state == "22"


async def test_light_level_comes_with_motion(hass: HomeAssistant, sensor_site) -> None:
    await _configure(hass)
    lux = "sensor.office_sensor_illuminance"
    assert hass.states.get(lux).state == STATE_UNKNOWN
    gw = sensor_site.instances[-1]
    gw.push((4, 102), 0x02CA, bytes.fromhex(MOVING))
    await hass.async_block_till_done()
    assert hass.states.get(lux).state == "16"
    assert hass.states.get("binary_sensor.office_sensor_motion").state == STATE_ON
    gw.push((4, 102), 0x02CA, bytes.fromhex(STILL))
    await hass.async_block_till_done()
    assert hass.states.get(lux).state == "10"
    assert hass.states.get("binary_sensor.office_sensor_motion").state == STATE_OFF


async def test_reconfigure_adds_sensors_to_an_old_entry(hass: HomeAssistant, sensor_site) -> None:
    """Entries made before sensor support get them by reconfiguring; names stay as they were."""
    old = [{"id": "lamp", "name": "Lamp", "type": "switch", "module": "My panel", "subnet": 4, "device": 200,
            "channel": 1}]
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id="192.168.1.50:6000",
        data={CONF_HOST: "192.168.1.50", CONF_PORT: 6000, CONF_DEVICES: old},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    for _ in range(2):  # a second time adds nothing
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.168.1.50", CONF_PORT: 6000}
        )
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        devices = entry.data[CONF_DEVICES]
        assert devices[0] == old[0] and len(devices) == 1 + 26 + 1  # and the infrared AC control of 4.57
        assert {d["module"] for d in devices if d["device"] == 200} == {"My panel"}
    assert hass.states.get("binary_sensor.my_panel_input_1").state == STATE_ON
