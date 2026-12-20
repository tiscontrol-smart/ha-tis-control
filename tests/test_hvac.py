"""The HVAC module: its status frame, commands, room temperature and Stand Alone setting."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from tis_smartbus import PanelType

from homeassistant.const import ATTR_ENTITY_ID, CONF_HOST, CONF_PORT, STATE_OFF, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.tis_control import hvac
from custom_components.tis_control.const import CONF_DEVICES, DOMAIN

ADDRESS = (1, 10)
OFF = "001e00017f1e011e1e00"  # LIVE: off, cool, fan auto, no room sensor, setpoints 30
FAHRENHEIT = "002e2201422e222e2e00"  # LIVE, just after the module was set to degF: room 66, setpoints 46
ENTITY = "climate.plant_ac"
SPEC = {"id": "ac", "name": "AC", "module": "Plant", "model": hvac.MODEL, "type": "climate", "subnet": 1, "device": 10}


class Module:
    """Plays the module: keeps the state it was given and answers as the real one does."""

    gateways: list = []

    def __init__(self, gateway_class, state: str = OFF, stand_alone: bool = True) -> None:
        self.state, self.stand_alone = bytearray.fromhex(state), stand_alone
        self.commands: list[str] = []
        self.demand = None  # what it calls for after the next command
        self.silent = False
        self.unit = 0
        self.limits = "003c" * 4  # LIVE, degC; as bytes: 0 to 60
        gateway_class.sensor_types = {ADDRESS: hvac.DEVICE_TYPE}
        gateway_class.request_hook = self.on_request

    def on_request(self, opcode: int, address: tuple[int, int], content: bytes) -> None:
        if address != ADDRESS:
            return
        gw = type(self).gateways[-1]
        gw.replies.pop((ADDRESS, opcode), None)
        if opcode == hvac.SET:
            self.commands.append(content.hex())
            low, high = bytes.fromhex(self.limits)[:2]
            if any(not low <= content[i] <= high for i in (1, 4, 5)):
                return  # LIVE: no answer at all, and nothing changes
            if not self.silent:
                power, cool, mode_fan, _, heat, auto, fourth, _ = content
                self.state[0:3] = bytes([power, cool, mode_fan])
                self.state[5], self.state[7], self.state[8] = heat, auto, fourth
        if self.silent:
            return
        if opcode == hvac.STATUS:
            gw.replies[(ADDRESS, opcode)] = self.state.hex()
        elif opcode == hvac.SET:
            gw.replies[(ADDRESS, opcode)] = "f8" + self.state.hex()
            if self.demand is not None:  # LIVE: the reply to a command still has the demand from before it
                self.state[6] = self.demand
        elif opcode == hvac.UNIT and self.unit is not None:
            gw.replies[(ADDRESS, opcode)] = f"00ffff0a{self.unit:02x}"
        elif opcode == hvac.LIMITS and content == hvac.LIMITS_READ:
            gw.replies[(ADDRESS, opcode)] = "f800" + self.limits
        elif opcode == hvac.OPTION and content == b"\x46":
            gw.replies[(ADDRESS, opcode)] = f"46{int(self.stand_alone):02x}f8"


@pytest.fixture
def module(fake_gateway):
    Module.gateways = fake_gateway.instances
    return Module(fake_gateway)


async def _setup(hass: HomeAssistant, spec: dict = SPEC) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: "192.168.1.50", CONF_PORT: 6000, CONF_DEVICES: [spec]}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _call(hass: HomeAssistant, service: str, **data) -> None:
    await hass.services.async_call("climate", service, {ATTR_ENTITY_ID: ENTITY, **data}, blocking=True)
    await hass.async_block_till_done()


async def _poll(hass: HomeAssistant, freezer) -> None:
    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)


def test_status_frame() -> None:
    plain = hvac.decode_status(hvac.STATUS_REPLY, bytes.fromhex(OFF))
    assert plain == hvac.decode_status(hvac.STATUS_REPLY, bytes.fromhex("f800" + OFF))  # LIVE, asked with [00]
    assert plain.demand == 0x01
    assert replace(plain, demand=None) == hvac.decode_status(hvac.SET_REPLY, bytes.fromhex("f8" + OFF))
    assert hvac.room_temperature(plain, False) is None and hvac.room_temperature(plain, True) is None  # 127: no sensor
    assert plain.fields[PanelType.COOL_SETPOINT] == 30
    assert hvac.encode_set(plain.fields, plain.fourth).hex() == "001e00011e1e1e00"
    assert hvac.decode_status(hvac.STATUS_REPLY, bytes.fromhex("011623011714011516" + "00")).room == 23
    assert hvac.decode_status(hvac.STATUS_REPLY, bytes.fromhex("00160001fb14011516" + "00")).room == -5
    assert hvac.decode_status(hvac.STATUS_REPLY, b"\xf8") is None
    assert hvac.decode_status(0xE0EB, bytes.fromhex(OFF)) is None
    assert hvac.decode_stand_alone(0x2025, bytes.fromhex("4600f8")) is False  # LIVE
    assert hvac.decode_stand_alone(0x2025, bytes.fromhex("4701f8")) is True  # LIVE
    assert hvac.decode_stand_alone(0x2025, bytes.fromhex("24f80301")) is None  # LIVE, another option


async def test_state_is_known_from_the_start(hass: HomeAssistant, module) -> None:
    module.state[4] = 23
    await _setup(hass)
    state = hass.states.get(ENTITY)
    assert state.state == STATE_OFF
    assert state.attributes["current_temperature"] == 23
    assert state.attributes["temperature"] == 30 and state.attributes["fan_mode"] == "auto"
    assert state.attributes["stand_alone"] is True
    assert not ir.async_get(hass).issues


async def test_commands_send_the_whole_state(hass: HomeAssistant, module) -> None:
    module.state[8] = 0x19
    await _setup(hass)
    gw = Module.gateways[-1]
    await _call(hass, "set_hvac_mode", hvac_mode="fan_only")
    assert module.commands[-1] == "011e20011e1e1900"
    await _call(hass, "set_fan_mode", fan_mode="medium")
    assert module.commands[-1] == "011e22011e1e1900"
    state = hass.states.get(ENTITY)
    assert state.state == "fan_only" and state.attributes["fan_mode"] == "medium"
    assert state.attributes["current_temperature"] is None
    # In automatic mode the module uses its own third setpoint.
    await _call(hass, "set_temperature", hvac_mode="heat_cool", temperature=24)
    assert module.commands[-1] == "011e32011e181900"
    assert hass.states.get(ENTITY).attributes["temperature"] == 24
    await _call(hass, "set_hvac_mode", hvac_mode="heat")
    await _call(hass, "set_temperature", temperature=21)
    assert module.commands[-1] == "011e120115181900"
    # A wall panel changes the fan: the next command keeps it.
    gw.push(ADDRESS, 0xE3D9, bytes.fromhex("050300"))
    await _call(hass, "turn_off")
    assert module.commands[-1] == "001e130115181900"
    assert hass.states.get(ENTITY).state == STATE_OFF
    assert not [t for t in gw.sent if t[0] == "panel"]


async def test_action_follows_what_the_module_calls_for(hass: HomeAssistant, freezer, module) -> None:
    await _setup(hass)

    def action() -> str | None:
        return hass.states.get(ENTITY).attributes.get("hvac_action")

    async def settle() -> None:
        freezer.tick(timedelta(seconds=4))
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert action() == "off"
    # LIVE pairs of mode and demand: cool low, heat low, automatic while heating, fan high, no demand.
    for mode, demand, expected in (
        ("cool", 0x03, "cooling"),
        ("heat", 0x13, "heating"),
        ("heat_cool", 0x13, "heating"),
        ("fan_only", 0x21, "fan"),
        ("cool", 0x20, "idle"),
    ):
        module.demand = demand
        await _call(hass, "set_hvac_mode", hvac_mode=mode)
        assert action() is None  # the reply still tells the old one
        await settle()
        assert action() == expected
    # The room reaches its temperature with no command: the next poll shows it.
    module.state[6] = 0x03
    await _poll(hass, freezer)
    assert action() == "cooling"
    # The outputs do not follow the module itself: do not claim that it cools.
    module.stand_alone = False
    await _poll(hass, freezer)
    assert action() is None
    module.stand_alone = True
    await _poll(hass, freezer)
    await _call(hass, "turn_off")
    assert action() == "off"


async def test_reads_after_a_command_are_one_and_stop_with_the_entry(hass: HomeAssistant, freezer, module) -> None:
    entry = await _setup(hass)
    gw = Module.gateways[-1]
    await _call(hass, "turn_on")
    await _call(hass, "set_fan_mode", fan_mode="low")
    reads = [r for r in gw.requests if r[0] == hvac.STATUS]
    freezer.tick(timedelta(seconds=4))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len([r for r in gw.requests if r[0] == hvac.STATUS]) == len(reads) + 1
    await _call(hass, "turn_off")
    assert await hass.config_entries.async_unload(entry.entry_id)
    before = len(gw.requests)
    freezer.tick(timedelta(seconds=4))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(gw.requests) == before


def test_unit_frames() -> None:
    def unit(opcode: int, content: str) -> bool | None:
        return hvac.decode_fahrenheit(opcode, bytes.fromhex(content))

    assert unit(hvac.UNIT_REPLY, "00ffff0a00") is False  # LIVE
    assert unit(hvac.UNIT_REPLY, "00ffff0a01") is True  # LIVE
    assert unit(hvac.UNIT_REPLY, "00ffff0a02") is None
    assert unit(hvac.UNIT_REPLY, "") is None
    assert unit(hvac.UNIT_SET_REPLY, "f8") is None
    assert unit(0xE121, "01") is None  # LIVE: the numbers stayed in degC with this one on
    in_f = hvac.decode_status(hvac.STATUS_REPLY, bytes.fromhex(FAHRENHEIT))
    assert hvac.room_temperature(in_f, True) == 66
    assert hvac.room_temperature(in_f, False) is None


async def test_module_in_fahrenheit_for_a_user_in_fahrenheit(hass: HomeAssistant, module) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    module.unit, module.state, module.limits = 1, bytearray.fromhex(FAHRENHEIT), "2064" * 4
    await _setup(hass)
    a = hass.states.get(ENTITY).attributes
    assert (a["current_temperature"], a["temperature"], a["min_temp"], a["max_temp"]) == (66, 46, 61, 86)
    await _call(hass, "set_temperature", hvac_mode="cool", temperature=72)
    assert module.commands[-1] == "014802012e2e2e00"  # the number goes out as it is, the rest as read
    assert hass.states.get(ENTITY).attributes["temperature"] == 72


async def test_module_in_fahrenheit_for_a_user_in_celsius(hass: HomeAssistant, module) -> None:
    module.unit, module.state, module.limits = 1, bytearray.fromhex(FAHRENHEIT), "2064" * 4
    await _setup(hass)
    a = hass.states.get(ENTITY).attributes
    assert a["current_temperature"] == pytest.approx(18.9) and a["temperature"] == pytest.approx(7.8)
    assert a["min_temp"] == pytest.approx(16.1) and a["max_temp"] == 30
    await _call(hass, "set_temperature", hvac_mode="heat", temperature=22)
    assert module.commands[-1] == "012e1201482e2e00"  # 22 degC is 71.6 degF
    assert hass.states.get(ENTITY).attributes["temperature"] == pytest.approx(22.2)


async def test_module_in_celsius_for_a_user_in_fahrenheit(hass: HomeAssistant, module) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    module.state[4] = 20
    await _setup(hass)
    a = hass.states.get(ENTITY).attributes
    assert (a["current_temperature"], a["temperature"], a["max_temp"]) == (68, 86, 86)
    await _call(hass, "set_temperature", hvac_mode="cool", temperature=72)
    assert module.commands[-1] == "011600011e1e1e00"


async def test_unit_changed_by_the_installer(hass: HomeAssistant, freezer, module) -> None:
    """The module resets its setpoints: show the new ones, and never send the old ones back."""
    await _setup(hass)
    assert hass.states.get(ENTITY).attributes["temperature"] == 30
    module.unit, module.state = 1, bytearray.fromhex(FAHRENHEIT)
    Module.gateways[-1].push(ADDRESS, hvac.UNIT_SET_REPLY, b"\xf8")
    await hass.async_block_till_done()
    a = hass.states.get(ENTITY).attributes
    assert a["temperature"] is None and a["current_temperature"] is None
    await _call(hass, "set_fan_mode", fan_mode="low")  # at once, before the module was read again
    assert module.commands[-1] == "002e23012e2e2e00"
    assert hass.states.get(ENTITY).attributes["current_temperature"] == pytest.approx(18.9)


async def test_unit_changed_without_being_heard(hass: HomeAssistant, freezer, module) -> None:
    await _setup(hass)
    module.unit, module.state = 1, bytearray.fromhex(FAHRENHEIT)
    await _poll(hass, freezer)
    a = hass.states.get(ENTITY).attributes
    assert a["temperature"] == pytest.approx(7.8) and a["current_temperature"] == pytest.approx(18.9)
    await _call(hass, "set_fan_mode", fan_mode="low")
    assert module.commands[-1] == "002e23012e2e2e00"


def test_limits_frames() -> None:
    limits = hvac.decode_limits(hvac.LIMITS_REPLY, bytes.fromhex("f800203c203c203c203c"))  # LIVE, degF
    assert limits == dict.fromkeys(hvac.SETPOINTS, (32, 60))
    assert hvac.decode_limits(hvac.LIMITS_REPLY, bytes.fromhex("f800")) == {}
    assert hvac.decode_limits(hvac.LIMITS_REPLY, bytes.fromhex("f8003c20" + "203c" * 3)).keys() == set(hvac.SETPOINTS[1:])
    assert hvac.decode_limits(hvac.STATUS_REPLY, bytes.fromhex("f800203c203c203c203c")) == {}


async def test_only_setpoints_the_module_accepts_are_offered(hass: HomeAssistant, freezer, module) -> None:
    """LIVE: just set to degF the module takes 32 to 60 only, below the usual limits, and ignores the rest."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    module.unit, module.state, module.limits = 1, bytearray.fromhex(FAHRENHEIT), "203c" * 4
    await _setup(hass)
    a = hass.states.get(ENTITY).attributes
    assert (a["min_temp"], a["max_temp"]) == (32, 60)
    with pytest.raises(ServiceValidationError):
        await _call(hass, "set_temperature", temperature=72)
    assert module.commands == []
    await _call(hass, "set_temperature", temperature=60)
    assert hass.states.get(ENTITY).attributes["temperature"] == 60
    # The installer opens the limits with the TIS software: found by the next poll.
    module.limits = "2050" * 4
    await _poll(hass, freezer)
    a = hass.states.get(ENTITY).attributes
    assert (a["min_temp"], a["max_temp"]) == (61, 80)


async def test_heating_setpoint_is_not_taken_for_the_cooling_one(hass: HomeAssistant, freezer, module) -> None:
    """LIVE: after a new heating setpoint the module reports it in the field of the cooling one."""
    await _setup(hass)
    await _call(hass, "set_temperature", hvac_mode="heat", temperature=22)
    for report in ("19041600", "04160000"):
        Module.gateways[-1].push(ADDRESS, 0xE3D9, bytes.fromhex(report))
    await _call(hass, "set_hvac_mode", hvac_mode="cool")
    assert module.commands[-1] == "011e0001161e1e00"  # cooling is still 30
    assert hass.states.get(ENTITY).attributes["temperature"] == 30


async def test_setpoint_changed_at_a_wall_panel_is_read(hass: HomeAssistant, freezer, module) -> None:
    await _setup(hass)
    module.state[0], module.state[1] = 1, 24
    Module.gateways[-1].push(ADDRESS, 0xE3D9, bytes.fromhex("04180000"))
    freezer.tick(timedelta(seconds=4))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(ENTITY).attributes["temperature"] == 24


async def test_module_that_does_not_tell_its_unit_is_in_celsius(hass: HomeAssistant, module) -> None:
    module.unit = None
    module.state[4] = 21
    await _setup(hass)
    assert hass.states.get(ENTITY).attributes["current_temperature"] == 21


async def test_unconfirmed_command_raises(hass: HomeAssistant, module) -> None:
    await _setup(hass)
    module.silent = True
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "turn_on")
    assert err.value.translation_key == "no_confirmation"
    assert len(module.commands) == 3
    assert hass.states.get(ENTITY).state == STATE_OFF


async def test_unavailable_and_back(hass: HomeAssistant, freezer, module) -> None:
    await _setup(hass)
    module.silent = True
    await _poll(hass, freezer)
    assert hass.states.get(ENTITY).state == STATE_OFF  # one missed poll is not enough
    await _poll(hass, freezer)
    assert hass.states.get(ENTITY).state == STATE_UNAVAILABLE
    module.silent = False
    await _poll(hass, freezer)
    assert hass.states.get(ENTITY).state == STATE_OFF


async def test_stand_alone_off_is_shown_in_repairs(hass: HomeAssistant, freezer, module) -> None:
    module.stand_alone = False
    entry = await _setup(hass)
    issues = ir.async_get(hass).issues
    assert [i.translation_key for i in issues.values()] == ["hvac_stand_alone"]
    assert hass.states.get(ENTITY).attributes["stand_alone"] is False
    module.stand_alone = True
    await _poll(hass, freezer)
    assert not issues
    module.stand_alone = False
    await _poll(hass, freezer)
    assert issues
    await hass.config_entries.async_remove(entry.entry_id)
    assert not issues


async def test_module_from_a_studio_list_is_recognised(hass: HomeAssistant, module) -> None:
    """A Studio list has no model: the module is known by the type it answers with."""
    await _setup(hass, {k: v for k, v in SPEC.items() if k != "model"})
    assert hass.states.get(ENTITY).state == STATE_OFF
    await _call(hass, "turn_on")
    assert module.commands == ["011e00011e1e1e00"]


async def test_wall_panel_keeps_panel_commands(hass: HomeAssistant, fake_gateway) -> None:
    """Another device type that answers the same read is still driven the old way."""
    fake_gateway.sensor_replies = {(ADDRESS, hvac.STATUS): OFF}
    await _setup(hass, {k: v for k, v in SPEC.items() if k != "model"})
    assert hass.states.get(ENTITY).state == STATE_UNKNOWN
    await _call(hass, "turn_on")
    assert fake_gateway.instances[-1].sent[-1] == ("panel", 1, 10, 0x03, 1)
