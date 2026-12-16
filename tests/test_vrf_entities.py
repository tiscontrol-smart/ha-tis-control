"""VRF entries: config flow, entities, polling, commands and faults, against the simulated gateway."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.tis_control.const import DOMAIN
from custom_components.tis_control.diagnostics import async_get_config_entry_diagnostics
from custom_components.tis_control.vrf import hub as vrf_hub, modbus
from custom_components.tis_control.vrf.model import (
    Capabilities,
    SpecialFeatures,
    SupportedFans,
    SupportedModes,
    UnitAddress,
)
from homeassistant import config_entries
from homeassistant.components.climate import (
    ATTR_FAN_MODE,
    ATTR_FAN_MODES,
    ATTR_HVAC_MODE,
    ATTR_HVAC_MODES,
    ATTR_SWING_HORIZONTAL_MODE,
    ATTR_SWING_HORIZONTAL_MODES,
    ATTR_SWING_MODE,
    ATTR_SWING_MODES,
    DOMAIN as CLIMATE_DOMAIN,
    ClimateEntityFeature,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    ATTR_TEMPERATURE,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util
from tests.vrf_simulator import FULL_CAPABILITIES, VrfSimulator

COOL_FAN_ONLY = Capabilities(
    brand=0x0A,
    modes=SupportedModes.COOL | SupportedModes.FAN,
    fans=SupportedFans.HIGH | SupportedFans.LOW,
    max_temp=28,
    min_temp=18,
    special=SpecialFeatures(0),
)
UNIT = "climate.vrf_unit_0_1_gateway_1"


@pytest.fixture(autouse=True)
def short_timeouts():
    """Lost replies are waited for 0.1 s instead of 1 s, so these tests stay quick."""
    with patch.object(modbus, "REPLY_TIMEOUT", 0.1):
        yield


def _units(*names: str) -> list[UnitAddress]:
    return [UnitAddress.parse(n) for n in names]


async def _setup(hass: HomeAssistant, sim: VrfSimulator) -> MockConfigEntry:
    gateways = [
        {"slave": slave, "capabilities": g.capabilities.as_dict(), "units": [str(u) for u in sorted(g.units)]}
        for slave, g in sim.gateways.items()
    ]
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"vrf:127.0.0.1:{sim.port}",
        title="TIS VRF",
        data={"kind": "vrf", "connection": "rtu_over_tcp", "host": "127.0.0.1", "port": sim.port, "gateways": gateways},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _poll(hass: HomeAssistant, seconds: float = 10.0) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done(wait_background_tasks=True)


async def _call(hass: HomeAssistant, service: str, **data) -> None:
    await hass.services.async_call(CLIMATE_DOMAIN, service, {ATTR_ENTITY_ID: UNIT, **data}, blocking=True)


@pytest.fixture
def two_gateways(vrf_sim: VrfSimulator) -> VrfSimulator:
    vrf_sim.add_gateway(1, _units("0-0", "0-1", "0-2"))
    vrf_sim.add_gateway(2, _units("1-5"), COOL_FAN_ONLY)
    unit = vrf_sim.unit(1, "0-1")
    unit.power, unit.mode, unit.setpoint, unit.fan, unit.louvre, unit.room_temp = True, 0x01, 23, 0x01, 0x00, 27
    return vrf_sim


async def test_entities_show_what_the_capabilities_allow(hass: HomeAssistant, two_gateways: VrfSimulator) -> None:
    entry = await _setup(hass, two_gateways)
    assert entry.state is ConfigEntryState.LOADED

    state = hass.states.get(UNIT)
    assert state.state == "cool"
    assert state.attributes[ATTR_TEMPERATURE] == 23 and state.attributes["current_temperature"] == 27
    assert state.attributes[ATTR_HVAC_MODES] == ["off", "cool", "heat", "fan_only", "dry"]
    assert state.attributes[ATTR_FAN_MODES] == ["auto", "low", "medium", "high"]
    assert state.attributes[ATTR_FAN_MODE] == "high"
    assert state.attributes[ATTR_SWING_MODES][0] == "on" and len(state.attributes[ATTR_SWING_MODES]) == 7
    assert state.attributes[ATTR_SWING_MODE] == "on" and state.attributes[ATTR_SWING_HORIZONTAL_MODE] == "on"
    assert state.attributes["min_temp"] == 16 and state.attributes["max_temp"] == 30
    assert hass.states.get("climate.vrf_unit_0_0_gateway_1").state == "off"

    # A system that only cools and fans, with two fan speeds and no vanes, offers only that.
    small = hass.states.get("climate.vrf_unit_1_5_gateway_2")
    assert small.attributes[ATTR_HVAC_MODES] == ["off", "cool", "fan_only"]
    assert small.attributes[ATTR_FAN_MODES] == ["low", "high"]
    assert ATTR_SWING_MODES not in small.attributes and ATTR_SWING_HORIZONTAL_MODES not in small.attributes
    features = ClimateEntityFeature(small.attributes[ATTR_SUPPORTED_FEATURES])
    assert ClimateEntityFeature.SWING_MODE not in features and ClimateEntityFeature.FAN_MODE in features
    assert (small.attributes["min_temp"], small.attributes["max_temp"]) == (18, 28)

    # Units hang under their gateway's device.
    registry = dr.async_get(hass)
    gateway = registry.async_get_device_by_identifier((DOMAIN, f"{entry.entry_id}_vrf_1"), entry.entry_id)
    unit = registry.async_get_device_by_identifier((DOMAIN, f"{entry.entry_id}_vrf_1_0_1"), entry.entry_id)
    assert gateway.model == "TIS-VRF-AC (Simulator)" and unit.via_device_id == gateway.id
    assert unit.manufacturer == "Simulator"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_commands_reach_the_unit(hass: HomeAssistant, two_gateways: VrfSimulator) -> None:
    await _setup(hass, two_gateways)
    sim_unit = two_gateways.unit(1, "0-1")

    await _call(hass, "set_hvac_mode", **{ATTR_HVAC_MODE: "heat"})
    assert sim_unit.power and sim_unit.mode == 0x08
    assert hass.states.get(UNIT).state == "heat"

    await _call(hass, "set_temperature", **{ATTR_TEMPERATURE: 21.4})
    assert sim_unit.setpoint == 21
    # Outside the system's own limits (16-30 here) Home Assistant refuses before anything is sent.
    with pytest.raises(HomeAssistantError):
        await _call(hass, "set_temperature", **{ATTR_TEMPERATURE: 40})
    assert sim_unit.setpoint == 21

    await _call(hass, "set_swing_mode", **{ATTR_SWING_MODE: "position_3"})
    await _call(hass, "set_fan_mode", **{ATTR_FAN_MODE: "low"})
    await _call(hass, "set_swing_horizontal_mode", **{ATTR_SWING_HORIZONTAL_MODE: "position_5"})
    # Vanes and fan share one word: each change keeps the others.
    assert (sim_unit.louvre, sim_unit.fan) == (0x35, 0x04)
    state = hass.states.get(UNIT)
    assert state.attributes[ATTR_SWING_MODE] == "position_3"
    assert state.attributes[ATTR_SWING_HORIZONTAL_MODE] == "position_5"
    assert state.attributes[ATTR_FAN_MODE] == "low"

    await _call(hass, "turn_off")
    assert not sim_unit.power and hass.states.get(UNIT).state == "off"
    await _call(hass, "turn_on")
    assert sim_unit.power and hass.states.get(UNIT).state == "heat"

    # What the simulator holds is what the next poll reads back.
    await _poll(hass)
    assert hass.states.get(UNIT).state == "heat"
    assert hass.states.get(UNIT).attributes[ATTR_TEMPERATURE] == 21


async def test_wall_controller_changes_are_read_back(hass: HomeAssistant, two_gateways: VrfSimulator) -> None:
    await _setup(hass, two_gateways)
    unit = two_gateways.unit(1, "0-1")
    unit.mode, unit.setpoint, unit.room_temp = 0x02, 25, 24
    await _poll(hass)
    state = hass.states.get(UNIT)
    assert state.state == "dry" and state.attributes[ATTR_TEMPERATURE] == 25
    assert state.attributes["current_temperature"] == 24
    # A mode the document has no control value for is shown as unknown, its code as an attribute.
    unit.mode = 0x05
    await _poll(hass)
    state = hass.states.get(UNIT)
    assert state.state == "unknown" and state.attributes["mode_code"] == 5


async def test_a_command_shows_until_the_unit_follows(hass: HomeAssistant, two_gateways: VrfSimulator) -> None:
    """The gateway relays commands to the VRF bus; a poll in between must not flip the card back."""
    await _setup(hass, two_gateways)
    two_gateways.gateways[1].ignore_writes = True
    await _call(hass, "set_temperature", **{ATTR_TEMPERATURE: 19})
    await _poll(hass)
    assert hass.states.get(UNIT).attributes[ATTR_TEMPERATURE] == 19
    # Room temperature (not commanded) still comes from the unit meanwhile.
    two_gateways.unit(1, "0-1").room_temp = 22
    await _poll(hass)
    assert hass.states.get(UNIT).attributes["current_temperature"] == 22
    assert hass.states.get(UNIT).attributes[ATTR_TEMPERATURE] == 19
    # The unit never followed: after the hold, what it reports wins.
    with patch.object(vrf_hub, "HOLD_SECONDS", 0):
        await _call(hass, "set_temperature", **{ATTR_TEMPERATURE: 20})
        await _poll(hass)
    assert hass.states.get(UNIT).attributes[ATTR_TEMPERATURE] == 23


async def test_faults(hass: HomeAssistant, two_gateways: VrfSimulator) -> None:
    await _setup(hass, two_gateways)
    fault = "binary_sensor.vrf_unit_0_1_gateway_1_fault"
    code = "sensor.vrf_unit_0_1_gateway_1_fault_code"
    assert hass.states.get(fault).state == STATE_OFF and hass.states.get(code).state == "0"
    unit = two_gateways.unit(1, "0-1")
    unit.fault, unit.fault_code = True, 1
    await _poll(hass)
    assert hass.states.get(fault).state == STATE_ON and hass.states.get(code).state == "1"
    unit.fault, unit.fault_code = False, 0
    await _poll(hass)
    assert hass.states.get(fault).state == STATE_OFF


async def test_lost_replies_and_a_silent_gateway(hass: HomeAssistant, two_gateways: VrfSimulator) -> None:
    await _setup(hass, two_gateways)
    # One lost reply is asked again at once: nothing changes.
    two_gateways.drop_requests = 1
    await _poll(hass)
    assert hass.states.get(UNIT).state == "cool"
    # A command the gateway never confirms (sent twice) is reported to the user.
    two_gateways.drop_requests = 2
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await _call(hass, "turn_off")
    assert two_gateways.unit(1, "0-1").power
    # A gateway that stops answering: one missed cycle is tolerated, the second makes its units unavailable.
    gateway = two_gateways.gateways.pop(1)
    await _poll(hass)
    assert hass.states.get(UNIT).state == "cool"
    await _poll(hass)
    assert hass.states.get(UNIT).state == STATE_UNAVAILABLE
    assert hass.states.get("climate.vrf_unit_1_5_gateway_2").state == "off"  # the other gateway is fine
    two_gateways.gateways[1] = gateway
    await _poll(hass)
    assert hass.states.get(UNIT).state == "cool"


async def test_setup_retries_when_the_line_is_down(hass: HomeAssistant, two_gateways: VrfSimulator) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"kind": "vrf", "connection": "rtu_over_tcp", "host": "127.0.0.1", "port": 1, "gateways": [
            {"slave": 1, "capabilities": FULL_CAPABILITIES.as_dict(), "units": ["0-0"]}]},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_gateway_silent_at_startup_uses_saved_capabilities(
    hass: HomeAssistant, two_gateways: VrfSimulator
) -> None:
    two_gateways.drop_requests = 2  # gateway 1's capability read is lost twice
    await _setup(hass, two_gateways)
    assert hass.states.get(UNIT).state == "cool"


async def test_diagnostics(hass: HomeAssistant, two_gateways: VrfSimulator) -> None:
    entry = await _setup(hass, two_gateways)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["capabilities"][1]["brand_name"] == "Simulator"
    assert diag["units"]["1/0-1"]["online"] is True and len(diag["units"]["1/0-1"]["raw"]) == 6


# ---- config flow ----


async def _start_vrf(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "vrf"})
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "vrf_network"})


def _form(sim: VrfSimulator, slaves: str = "1, 2", systems: str = "0-1") -> dict:
    return {"host": "127.0.0.1", "port": sim.port, "connection": "rtu_over_tcp", "slaves": slaves, "systems": systems}


async def test_flow_finds_the_units(hass: HomeAssistant, two_gateways: VrfSimulator) -> None:
    result = await _start_vrf(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "vrf_network"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], _form(two_gateways, slaves="x"))
    assert result["errors"] == {"slaves": "invalid_slaves"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], _form(two_gateways, systems="0-30"))
    assert result["errors"] == {"systems": "invalid_systems"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], _form(two_gateways, slaves="1, 2, 3"))
    assert result["errors"] == {"base": "vrf_gateway_silent"}
    assert result["description_placeholders"]["silent"] == "3"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], _form(two_gateways, systems="5"))
    assert result["errors"] == {"base": "vrf_no_units"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], _form(two_gateways))
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "vrf_confirm"
    assert result["description_placeholders"]["count"] == "4"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data["kind"] == "vrf" and data["connection"] == "rtu_over_tcp"
    assert [(g["slave"], g["units"]) for g in data["gateways"]] == [(1, ["0-0", "0-1", "0-2"]), (2, ["1-5"])]
    assert data["gateways"][1]["capabilities"] == COOL_FAN_ONLY.as_dict()
    await hass.async_block_till_done()
    assert hass.states.get(UNIT).state == "cool"

    # The same line cannot be added twice.
    result = await _start_vrf(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], _form(two_gateways))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"

    # A VRF entry has no gateway IP to change.
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "vrf_reconfigure"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_flow_cannot_connect(hass: HomeAssistant, two_gateways: VrfSimulator) -> None:
    result = await _start_vrf(hass)
    form = {**_form(two_gateways), "port": 1}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], form)
    assert result["errors"] == {"base": "cannot_connect"}


async def test_flow_serial_port_missing(hass: HomeAssistant, socket_enabled: None) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "vrf"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "vrf_serial"})
    assert result["step_id"] == "vrf_serial"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"serial_port": "/dev/does-not-exist", "baudrate": 9600, "parity": "even", "slaves": "1", "systems": "0"},
    )
    assert result["errors"] == {"base": "cannot_connect"}
