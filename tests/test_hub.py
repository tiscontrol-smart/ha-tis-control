"""Hub behaviour carried over from the Home Assistant core review: polling, availability, shutdown, errors."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from tis_smartbus import OpCode, TISConnectionError

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, CONF_HOST, CONF_PORT, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.tis_control.const import CONF_DEVICES, DOMAIN, MAX_PARALLEL_READS, POLL_INTERVAL

from test_entities import DEVICES, _setup


def _tick(hass: HomeAssistant, freezer) -> None:
    freezer.tick(POLL_INTERVAL + timedelta(seconds=1))
    async_fire_time_changed(hass)


async def test_unload_stops_a_running_scan(hass: HomeAssistant, freezer, fake_gateway) -> None:
    """Unloading while a scan waits on a reply stops the scan before the connection closes."""
    entry = await _setup(hass)
    gw = fake_gateway.instances[-1]
    release = asyncio.Event()
    finished = False
    calls = 0

    async def slow_read(subnet: int, device: int, timeout: float = 2.0) -> list[int] | None:
        nonlocal finished, calls
        calls += 1
        await release.wait()
        finished = True
        return gw.levels.get((subnet, device))

    gw.read_channels = slow_read
    _tick(hass, freezer)
    for _ in range(5):
        await asyncio.sleep(0)
    started = calls
    assert started

    assert await hass.config_entries.async_unload(entry.entry_id)
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert gw.close_calls == 1
    assert not finished
    assert calls == started


async def test_setup_retries_when_first_read_fails(hass: HomeAssistant, fake_gateway) -> None:
    """A failure during the first read closes the connection and retries later."""

    async def broken(*_: object, **__: object) -> None:
        raise TISConnectionError("not connected")

    with patch.object(fake_gateway, "read_channels", broken):
        entry = MockConfigEntry(
            domain=DOMAIN, data={CONF_HOST: "192.168.1.50", CONF_PORT: 6000, CONF_DEVICES: DEVICES}
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert fake_gateway.instances[-1].close_calls == 1


async def test_failed_platform_setup_closes_the_connection_once(hass: HomeAssistant, fake_gateway) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_HOST: "192.168.1.50", CONF_PORT: 6000, CONF_DEVICES: DEVICES}
    )
    entry.add_to_hass(hass)
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", side_effect=ImportError("light platform")
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert fake_gateway.instances[-1].close_calls == 1


async def test_large_site_is_read_a_few_modules_at_a_time(hass: HomeAssistant, fake_gateway) -> None:
    """Thirty dimmers behind one gateway all stay available.

    The bus serves one frame at a time, so a gateway can only answer so many reads inside the read timeout.
    The fake times out a read that starts with more than 25 others already waiting, which is where a real
    9600-baud bus runs past 2 s. Reading every module at once lost the last five.
    """
    modules = [(2, device) for device in range(1, 31)]
    waiting = 0
    most_waiting = 0
    real_read = fake_gateway.read_channels

    async def serial_bus(self, subnet: int, device: int, timeout: float = 2.0) -> list[int] | None:
        nonlocal waiting, most_waiting
        waiting += 1
        most_waiting = max(most_waiting, waiting)
        too_late = waiting > 25
        try:
            for _ in range(3):  # let every other read that is allowed to start, start
                await asyncio.sleep(0)
            return None if too_late else await real_read(self, subnet, device, timeout)
        finally:
            waiting -= 1

    devices = [
        {"id": f"d{d}", "name": "Light", "module": f"Dimmer {d}", "type": "light", "subnet": s, "device": d,
         "channel": 1, "dimmable": True}
        for s, d in modules
    ]
    with patch.object(fake_gateway, "read_channels", serial_bus):
        orig_init = fake_gateway.__init__

        def init(self, *args, **kwargs) -> None:
            orig_init(self, *args, **kwargs)
            for address in modules:
                self.levels[address] = [100]

        with patch.object(fake_gateway, "__init__", init):
            entry = MockConfigEntry(
                domain=DOMAIN, data={CONF_HOST: "192.168.1.60", CONF_PORT: 6000, CONF_DEVICES: devices}
            )
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

    assert most_waiting == MAX_PARALLEL_READS
    states = [hass.states.get(f"light.dimmer_{d}_light") for _, d in modules]
    assert [state.state if state else None for state in states] == [STATE_ON] * 30


async def test_poll_does_not_replay_an_older_reading(hass: HomeAssistant, freezer, fake_gateway) -> None:
    """A wall switch heard after the status reply wins over the level the read returns."""
    await _setup(hass)
    gw = fake_gateway.instances[-1]
    real_read = type(gw).read_channels

    async def read_then_switch(subnet: int, device: int, timeout: float = 2.0) -> list[int] | None:
        levels = await real_read(gw, subnet, device, timeout)  # reply on the bus: channel 1 at 100
        if (subnet, device) == (1, 5):
            gw.push((1, 5), OpCode.SINGLE_CHANNEL_REPLY, bytes.fromhex("01f800"))  # then switched off
        return levels

    gw.read_channels = read_then_switch
    _tick(hass, freezer)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("light.living_dimmer_main").state == STATE_OFF


async def test_heard_during_a_failed_read_stays_available(hass: HomeAssistant, freezer, fake_gateway) -> None:
    await _setup(hass)
    gw = fake_gateway.instances[-1]

    async def lost_reply(subnet: int, device: int, timeout: float = 2.0) -> list[int] | None:
        if (subnet, device) == (1, 5):
            gw.push((1, 5), OpCode.SINGLE_CHANNEL_REPLY, bytes.fromhex("01f832"))  # heard, read times out
            return None
        return gw.levels.get((subnet, device))

    gw.read_channels = lost_reply
    _tick(hass, freezer)
    await hass.async_block_till_done(wait_background_tasks=True)
    main = hass.states.get("light.living_dimmer_main")
    assert main.state == STATE_ON and main.attributes["brightness"] == 128


async def test_unavailable_and_back(hass: HomeAssistant, freezer, fake_gateway) -> None:
    await _setup(hass)
    gw = fake_gateway.instances[-1]
    saved = gw.levels.pop((1, 5))
    _tick(hass, freezer)
    await hass.async_block_till_done(wait_background_tasks=True)
    # one poll without an answer is a busy bus, not a dead module
    assert hass.states.get("light.living_dimmer_main").state == STATE_ON
    _tick(hass, freezer)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("light.living_dimmer_main").state == STATE_UNAVAILABLE
    assert hass.states.get("switch.living_dimmer_pump").state == STATE_UNAVAILABLE
    # curtain, scene and AC modules are not read, so they stay available
    assert hass.states.get("cover.tis_1_6_curtain").state != STATE_UNAVAILABLE

    gw.levels[(1, 5)] = saved
    _tick(hass, freezer)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("light.living_dimmer_main").state == STATE_ON


async def test_a_lost_reply_is_read_again(hass: HomeAssistant, freezer, fake_gateway) -> None:
    """On a real bus about one read in several is lost while a controller polls; the retry catches it."""
    await _setup(hass)
    gw = fake_gateway.instances[-1]
    real_read = type(gw).read_channels
    lost: list[tuple[int, int]] = []

    async def lose_first(subnet: int, device: int, timeout: float = 2.0) -> list[int] | None:
        if (subnet, device) not in lost:
            lost.append((subnet, device))
            return None
        return await real_read(gw, subnet, device, timeout)

    gw.read_channels = lose_first
    for _ in range(3):
        _tick(hass, freezer)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get("light.living_dimmer_main").state == STATE_ON
    assert (1, 5) in lost


async def test_scan_still_running_skips_the_next_tick(hass: HomeAssistant, freezer, fake_gateway) -> None:
    await _setup(hass)
    gw = fake_gateway.instances[-1]
    release = asyncio.Event()
    calls = 0

    async def slow_read(subnet: int, device: int, timeout: float = 2.0) -> list[int] | None:
        nonlocal calls
        calls += 1
        await release.wait()
        return gw.levels.get((subnet, device))

    gw.read_channels = slow_read
    _tick(hass, freezer)
    for _ in range(5):
        await asyncio.sleep(0)
    first = calls
    _tick(hass, freezer)
    for _ in range(5):
        await asyncio.sleep(0)
    assert calls == first
    release.set()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_turn_on_restores_level_set_elsewhere(hass: HomeAssistant, fake_gateway) -> None:
    await _setup(hass)
    gw = fake_gateway.instances[-1]
    gw.push((1, 5), OpCode.SINGLE_CHANNEL_REPLY, bytes.fromhex("02f81e"))  # wall panel: spots to 30 %
    gw.push((1, 5), OpCode.SINGLE_CHANNEL_REPLY, bytes.fromhex("02f800"))  # then off
    await hass.async_block_till_done()
    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: "light.living_dimmer_spots"}, blocking=True
    )
    assert gw.sent[-1] == ("channel", 1, 5, 2, 30, 0)


@patch("custom_components.tis_control.hub.CONFIRM_TIMEOUT", 0.01)
async def test_a_lost_command_is_sent_again(hass: HomeAssistant, fake_gateway) -> None:
    """On a real bus 2 in 10 commands were lost; an unconfirmed command is sent again."""
    await _setup(hass)
    gw = fake_gateway.instances[-1]
    fake_gateway.lose_commands = 2
    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: "light.living_dimmer_spots", "brightness": 128}, blocking=True
    )
    assert gw.sent[-3:] == [("channel", 1, 5, 2, 50, 0)] * 3
    assert gw.levels[(1, 5)][1] == 50
    assert hass.states.get("light.living_dimmer_spots").attributes["brightness"] == 128

    sent = len(gw.sent)
    await hass.services.async_call("switch", "turn_off", {ATTR_ENTITY_ID: "switch.living_dimmer_pump"}, blocking=True)
    assert len(gw.sent) == sent + 1  # confirmed at once: sent once


@patch("custom_components.tis_control.hub.CONFIRM_TIMEOUT", 0.01)
async def test_unconfirmed_command_raises(hass: HomeAssistant, fake_gateway) -> None:
    await _setup(hass)
    gw = fake_gateway.instances[-1]
    fake_gateway.lose_commands = 3
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(
            "light", "turn_off", {ATTR_ENTITY_ID: "light.living_dimmer_main"}, blocking=True
        )
    assert err.value.translation_key == "no_confirmation"
    assert gw.sent[-3:] == [("channel", 1, 5, 1, 0, 0)] * 3
    assert hass.states.get("light.living_dimmer_main").state == STATE_ON  # not shown as done


@pytest.mark.parametrize(
    ("domain", "service", "entity_id", "data"),
    [
        ("light", "turn_on", "light.living_dimmer_spots", {}),
        ("switch", "turn_off", "switch.living_dimmer_pump", {}),
        ("cover", "open_cover", "cover.tis_1_6_curtain", {}),
        ("button", "press", "button.tis_1_8_movie", {}),
        ("climate", "set_temperature", "climate.living_ac_ac", {"temperature": 22}),
    ],
)
async def test_send_failure_raises(
    hass: HomeAssistant, fake_gateway, domain: str, service: str, entity_id: str, data: dict
) -> None:
    """A command the bus connection cannot send is reported, on every platform."""
    await _setup(hass)
    fake_gateway.fail_send = True
    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(domain, service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True)
    assert err.value.translation_key == "cannot_send"
