"""Zigbee devices, alarm areas, bus audio, fan outputs and radiator valves.

Frames marked LIVE were captured from a real TIS-ZIG-PORT; everything sent to a module is only simulated.
"""

from __future__ import annotations

import pytest
from tis_smartbus import DiscoveredDevice, lookup

from custom_components.tis_control import audio, bus_sensors, products, security, zigbee
from custom_components.tis_control.const import CONF_DEVICES
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from test_products import _call, _configure

ADDRESS = (1, 20)
# LIVE: a colour light and two switched lights, all three without power.
LIGHTS = "7310ffff000103" "000ed6b71304000132323200013232320012ea181101000000000000000000000013ea18110200000000000000000000"
SENSORS = (  # LIVE: smoke, key fob, water, gas, gas, siren, gas
    "7320ffff000107"
    "000422bf230200000000646460 79e90101000000"
    "0006891f25030000000000646c255d0101000000"
    "000c9135240400000000646469612d0101000000"
    "000da871260500000000646468255c0102000000"
    "0010f039260600000000646469 5d1c0102000000"
    "001146da27070000000064646 96b8e0001000000"
    "0017f7bf260800000000640000000001020000 00"
).replace(" ", "")
CURTAINS = "7340ffff000101" "00055b0a410304 04646bd782".replace(" ", "")  # LIVE


def _b(text: str) -> bytes:
    return bytes.fromhex(text)


def test_live_status_pages() -> None:
    lights = zigbee.decode_status(_b(LIGHTS))
    assert lights["zb14_online"] is False and lights["zb14_level"] == 50 and lights["zb14_hue"] == 50
    assert lights["zb18_level"] == lights["zb19_level"] == 0
    curtain = zigbee.decode_status(_b(CURTAINS))
    assert curtain == {"zb5_position": 4}
    # The same curtain asked for by its number: shorter, without the time.
    assert zigbee.decode_status(_b("7340000500010100055b0a41030404")) == curtain


def test_live_sensors() -> None:
    fields = zigbee.decode_status(_b(SENSORS))
    assert {k for k in fields if k.endswith("alarm")} == {f"zb{n}_alarm" for n in (4, 6, 12, 13, 16, 17, 23)}
    assert not any(v for k, v in fields.items() if k.endswith(("alarm", "tamper")))


@pytest.mark.parametrize("page", ["", "73", "7310ffff000100", "7310ffff00010301", "7399ffff00010100055b0a41030404"])
def test_odd_status_pages(page: str) -> None:
    assert zigbee.decode_status(_b(page)) == {}


def test_sensor_flags() -> None:
    def status(flags: str) -> dict:
        return zigbee.decode_status(_b("7320ffff000101" + "0007aaaa2101" + flags + "ff"))

    assert status("01000000") == {"zb7_alarm": True, "zb7_tamper": False}
    assert status("00020000") == {"zb7_alarm": False, "zb7_tamper": True}
    assert status("ffffffff") == {}  # nothing heard since the gateway started


def test_decode_security_and_audio() -> None:
    assert security.decode(_b("0103")) == {"area_1": 3}  # LIVE
    assert security.decode(_b("0100")) == {"area_1": 6}
    assert security.decode(_b("0107")) == security.decode(_b("0903")) == {}
    assert audio.decode(_b("210404" "28")) == {"audio_source": 4, "audio_volume": 40}
    assert audio.decode(_b("210481") + b"\x023/12\x03\x0298.5\x03")["radio_station"] == 3
    assert audio.decode(_b("210480") + b"\x02Radio One\x03")["radio_name"] == "Radio One"


def test_fan_outputs() -> None:
    def fans(code: int, levels: list[int] | None) -> tuple[int, ...]:
        return products.fans(lookup(code), products.Answers(levels=levels))

    assert fans(0x80B9, [0] * 4) == (1, 2, 3, 4)
    assert fans(0x801B, [0] * 3) == (70,)
    assert fans(0x801B, None) == fans(0x801C, [0] * 5) == ()


# ---- in Home Assistant ----


def _site(fake, code: int, replies: dict, levels: list[int] | None = None) -> None:
    fake.modules = [DiscoveredDevice(*ADDRESS, lookup(code), "Module")]
    fake.sensor_types = {ADDRESS: code}
    fake.sensor_replies = {(ADDRESS, *key): value for key, value in replies.items()}
    fake.module_levels = {ADDRESS: levels} if levels is not None else {}


def _record(number: int, name: str) -> tuple[tuple[int, bytes], str]:
    ask = bytes([0x7B, number >> 8, number & 255])
    return (0x2024, ask), (ask + b"\xf8\x00\x00" + name.encode().ljust(10, b"\0") + bytes(40)).hex()


def _zigbee(fake, lights: str = "", sensors: str = SENSORS, extra: dict | None = None) -> None:
    empty = "ffff000100"
    pages = {0x10: lights or "7310" + empty, 0x20: sensors, 0x40: CURTAINS}
    _site(fake, 0x807A, {
        **{(0x2024, bytes([0x73, kind, 0xFF, 0xFF, 0])): page for kind, page in pages.items()},
        **dict([_record(4, "Smoke"), _record(5, "Blind"), _record(12, "Leak"), _record(30, "Lamp")]),
        **(extra or {}),
    })


def _sent(gw, opcode: int) -> list[str]:
    return [content.hex() for op, *_, content in gw.requests if op == opcode]


async def test_zigbee_gateway(hass: HomeAssistant, fake_gateway) -> None:
    _zigbee(fake_gateway, LIGHTS, extra={(0x011E, b"\x01"): "0103"})
    entry = await _configure(hass)
    assert hass.states.get("binary_sensor.module_smoke").attributes["device_class"] == "smoke"
    assert hass.states.get("binary_sensor.module_leak").state == STATE_OFF
    assert hass.states.get("sensor.module_smoke_battery").state == "100"
    # Without power it is not reachable, whatever its last state was.
    assert hass.states.get("light.module_zigbee_device_14").state == STATE_UNAVAILABLE
    # An area nobody may be using is there, but switched off until someone wants it.
    area = er.async_get(hass).async_get("alarm_control_panel.module_security")
    assert area is not None and area.disabled_by is not None
    # The key fob and the siren only have a battery to show.
    names = {d["id"] for d in entry.data[CONF_DEVICES]}
    assert "1_20_zb6_battery" in names and "1_20_zb6" not in names and "1_20_zb17" not in names
    # The smoke detector goes off: the gateway's page is understood whoever asked for it.
    gw = fake_gateway.instances[-1]
    gw.push(ADDRESS, 0x2025, _b(SENSORS.replace("22bf230200", "22bf230201", 1)))
    await hass.async_block_till_done()
    assert hass.states.get("binary_sensor.module_smoke").state == STATE_ON


async def test_zigbee_curtain(hass: HomeAssistant, fake_gateway) -> None:
    _zigbee(fake_gateway, extra={(0xE3E0,): "03", (0x0031,): "03f828"})
    await _configure(hass)
    entity = "cover.module_blind"
    assert hass.states.get(entity).attributes["current_position"] == 4
    await _call(hass, "cover.open_cover", entity)
    await _call(hass, "cover.stop_cover", entity)
    await _call(hass, "cover.close_cover", entity)
    await _call(hass, "cover.set_cover_position", entity, position=40)
    gw = fake_gateway.instances[-1]
    assert _sent(gw, 0xE3E0) == ["0301000000", "0300000000", "0302000000"]
    assert _sent(gw, 0x0031) == ["03280000"]


@pytest.mark.parametrize(
    ("sort", "data", "sent", "shown"),
    [
        (1, {}, "09640000", {}),
        (2, {"brightness_pct": 40}, "09280000", {"brightness": 102}),
        (3, {"hs_color": (180, 100)}, "09647f00fe", {"hs_color": (180.0, 100.0)}),
        (4, {"color_temp_kelvin": 2700}, "09646400", {"color_temp_kelvin": 2700}),
    ],
)
async def test_zigbee_lights(hass: HomeAssistant, fake_gateway, sort, data, sent, shown) -> None:
    page = "7310ffff000101" + f"001eaaaa1{sort}09" + "0100000000"
    _zigbee(fake_gateway, page, extra={(0x2034,): "f809"})
    await _configure(hass)
    entity = "light.module_lamp"
    assert hass.states.get(entity).state == STATE_OFF
    await _call(hass, "light.turn_on", entity, **data)
    state = hass.states.get(entity)
    assert state.state == STATE_ON
    for name, value in shown.items():
        assert state.attributes[name] == value
    await _call(hass, "light.turn_off", entity)
    assert hass.states.get(entity).state == STATE_OFF
    commands = _sent(fake_gateway.instances[-1], 0x2034)
    assert commands[0] == sent and commands[1].startswith("0900")


async def test_zigbee_light_refused(hass: HomeAssistant, fake_gateway) -> None:
    _zigbee(fake_gateway, "7310ffff000101001eaaaa11090100000000", extra={(0x2034,): "f509"})
    await _configure(hass)
    with pytest.raises(HomeAssistantError):
        await _call(hass, "light.turn_on", "light.module_lamp")
    assert hass.states.get("light.module_lamp").state == STATE_OFF


async def test_security_module(hass: HomeAssistant, fake_gateway) -> None:
    modes = {1: 6, 2: 6}

    def play(opcode: int, address: tuple[int, int], content: bytes) -> None:
        gw = fake_gateway.instances[-1]
        if opcode == security.SET:
            modes[content[0]] = content[1]
            gw.replies[(ADDRESS, security.SET)] = content[:2].hex()
        if opcode == security.STATE:  # it has two areas, and answers for the first when asked for another
            area = content[0] if content[0] in modes else 1
            gw.replies[(ADDRESS, security.STATE)] = bytes([area, modes[area]]).hex()

    _site(fake_gateway, 0x0BE9, {})
    fake_gateway.request_hook = staticmethod(play)
    entry = await _configure(hass)
    assert [d["area"] for d in entry.data[CONF_DEVICES]] == [1, 2]
    entity = "alarm_control_panel.module_security_area_1"
    assert hass.states.get(entity).state == "disarmed"
    for service, state, mode in (
        ("alarm_arm_away", "armed_away", 2), ("alarm_arm_home", "armed_home", 5),
        ("alarm_arm_night", "armed_night", 3), ("alarm_arm_vacation", "armed_vacation", 1),
        ("alarm_disarm", "disarmed", 6),
    ):
        await _call(hass, f"alarm_control_panel.{service}", entity)
        assert hass.states.get(entity).state == state
        assert _sent(fake_gateway.instances[-1], security.SET)[-1] == f"01{mode:02x}0000"
    # Armed from a wall panel.
    fake_gateway.instances[-1].push(ADDRESS, security.SET_REPLY, b"\x01\x02")
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == "armed_away"


async def test_audio_player(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x8050, {(0x2012, b"\x05"): "210405"})
    await _configure(hass)
    gw, entity = fake_gateway.instances[-1], "media_player.module_audio_player"
    for content in (_b("21040428"), _b("210480") + b"Radio One\x03", _b("210481") + b"12/12\x0398.5\x03"):
        gw.push(ADDRESS, 0x2013, content)
    await hass.async_block_till_done()
    state = hass.states.get(entity)
    assert state.attributes["volume_level"] == 0.4 and state.attributes["media_title"] == "Radio One"
    await _call(hass, "media_player.volume_set", entity, volume_level=0.25)
    await _call(hass, "media_player.media_next_track", entity)
    await _call(hass, "media_player.media_stop", entity)
    assert [s[-1] for s in gw.sent if s[1] == 0x2012] == ["0419", "0ca001", "010100", "010000"]
    assert hass.states.get(entity).state == "idle"


async def test_fan_module_and_panel_fan(hass: HomeAssistant, fake_gateway) -> None:
    _site(fake_gateway, 0x80B9, {}, levels=[0, 60, 0, 0])
    await _configure(hass)
    assert hass.states.get("fan.module_fan_2").attributes["percentage"] == 66
    await _call(hass, "fan.set_percentage", "fan.module_fan_1", percentage=33)
    await _call(hass, "fan.turn_on", "fan.module_fan_3")
    await _call(hass, "fan.turn_off", "fan.module_fan_2")
    sent = [s[3:5] for s in fake_gateway.instances[-1].sent if s[0] == "channel"]
    assert sent == [(1, 30), (3, 60), (2, 0)]


async def test_radiator_valves(hass: HomeAssistant, fake_gateway) -> None:
    def valve(number: int, used: int) -> str:
        head = bytes([0x6F, number, 0xF8, 16, 0, 1, 1, number, used])
        return (head + bytes(30) + bytes([1, 22, 20, 31])).hex()

    _site(fake_gateway, 0x8062, {(0x2024, bytes([0x6F, n])): valve(n, int(n == 1)) for n in range(16)})
    entry = await _configure(hass)
    assert len(entry.data[CONF_DEVICES]) == 3
    assert hass.states.get("sensor.module_temperature_2").state == "20"
    assert hass.states.get("sensor.module_setpoint_2").state == "22"
    assert hass.states.get("sensor.module_battery_voltage_2").state == "3.1"


def test_new_reads_are_tried() -> None:
    for code, read in ((0x8050, "audio"), (0x8062, "trv_16"), (0x807A, "area_1"), (0x80A7, "inputs")):
        assert read in bus_sensors.reads_for(lookup(code))
