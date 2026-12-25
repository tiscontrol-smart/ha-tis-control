"""Fixtures: a fake TIS bus, so no hardware (and no UDP port 6000) is needed."""

from __future__ import annotations

from collections.abc import Callable, Generator
from unittest.mock import patch

import pytest
from tis_smartbus import DiscoveredDevice, OpCode, Telegram, TISConnectionError, lookup

pytest_plugins = "pytest_homeassistant_custom_component"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    return


class FakeGateway:
    """Stands in for tis_smartbus.TISGateway: one DIM-6CH-2A at 1.5 and one HVAC at 1.10."""

    instances: list[FakeGateway] = []
    fail_connect = False
    fail_send = False
    lose_commands = 0
    modules: list[DiscoveredDevice] = []
    sensor_replies: dict[tuple[tuple[int, int], int], str] = {}
    sensor_types: dict[tuple[int, int], int] = {}
    request_hook = None
    module_levels: dict[tuple[int, int], list[int]] = {}

    def __init__(self, host: str, port: int = 6000, **_: object) -> None:
        self.host, self.port = host, port
        self.local_ip = "192.168.1.200"
        self.sent: list[tuple] = []
        self.levels = {(1, 5): [100, 0, 40, 0, 0, 0], (4, 200): [0] * 20, **{k: list(v) for k, v in FakeGateway.module_levels.items()}}
        self.listeners: list[Callable[[Telegram], None]] = []
        # What sensor modules answer, by (address, request opcode); a missing one stays silent.
        self.replies: dict[tuple[tuple[int, int], int], str] = dict(FakeGateway.sensor_replies)
        self.requests: list[tuple] = []
        self.device_types: dict[tuple[int, int], int] = dict(FakeGateway.sensor_types)
        # Called with each request before it is answered, so a test can play a module that keeps state.
        self.on_request: Callable[[int, tuple[int, int], bytes], None] | None = FakeGateway.request_hook
        self.closed = False
        self.close_calls = 0
        FakeGateway.instances.append(self)

    async def connect(self) -> None:
        if FakeGateway.fail_connect:
            raise TISConnectionError("boom")

    async def close(self) -> None:
        self.closed = True
        self.close_calls += 1

    def add_listener(self, listener: Callable[[Telegram], None]) -> Callable[[], None]:
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)

    async def discover(self, timeout: float = 3.0) -> list[DiscoveredDevice]:
        return list(FakeGateway.modules)

    async def read_channels(self, subnet: int, device: int, timeout: float = 2.0) -> list[int] | None:
        # Like the library: the status reply goes to the bus listeners as well as to the reader.
        current = self.levels.get((subnet, device))
        if current is not None:
            self.push((subnet, device), OpCode.CHANNEL_STATUS_REPLY, bytes([len(current), *current]))
        return current

    async def request(
        self, opcode: int, subnet: int, device: int, content: bytes, reply_opcode: int, timeout: float = 2.0
    ) -> Telegram | None:
        # Like the library: the reply reaches the bus listeners first.
        self.requests.append((opcode, subnet, device, content))
        if FakeGateway.fail_send:
            raise TISConnectionError("not connected")
        if self.on_request is not None:
            self.on_request(opcode, (subnet, device), content)
        reply = self.replies.get(((subnet, device), opcode, content), self.replies.get(((subnet, device), opcode)))
        if reply is None:
            return None
        self.push((subnet, device), reply_opcode, bytes.fromhex(reply))
        return Telegram(subnet, device, 0x0135, reply_opcode, 255, 255, bytes.fromhex(reply), True)

    def _send(self, *telegram: object) -> None:
        if FakeGateway.fail_send:
            raise TISConnectionError("not connected")
        self.sent.append(telegram)

    def set_channel(self, subnet: int, device: int, channel: int, level: int, ramp_seconds: int = 0) -> None:
        self._send("channel", subnet, device, channel, level, ramp_seconds)
        # Like a real module: confirm on the bus at once, unless the bus "lost" this command.
        if FakeGateway.lose_commands:
            FakeGateway.lose_commands -= 1
            return
        if (subnet, device) in self.levels:
            self.levels[(subnet, device)][channel - 1] = level
            self.push((subnet, device), OpCode.SINGLE_CHANNEL_REPLY, bytes([channel, 0xF8, level]))

    def run_scene(self, subnet: int, device: int, area: int, number: int) -> None:
        self._send("scene", subnet, device, area, number)

    def send(self, opcode: int, subnet: int, device: int, content: bytes = b"") -> None:
        self._send("raw", int(opcode), subnet, device, content.hex())

    def curtain(self, subnet: int, device: int, channel: int, action) -> None:
        self._send("curtain", subnet, device, channel, int(action))

    def panel(self, subnet: int, device: int, kind, value: int) -> None:
        self._send("panel", subnet, device, int(kind), value)

    def push(self, src: tuple[int, int], opcode: int, content: bytes, device_type: int | None = None) -> None:
        """Simulate a telegram heard on the bus."""
        if device_type is None:
            device_type = self.device_types.get(src, 0x0258)
        tel = Telegram(src[0], src[1], device_type, opcode, 255, 255, content, True)
        for listener in list(self.listeners):
            listener(tel)


@pytest.fixture
def fake_gateway() -> Generator[type[FakeGateway]]:
    FakeGateway.instances = []
    FakeGateway.fail_connect = False
    FakeGateway.fail_send = False
    FakeGateway.lose_commands = 0
    FakeGateway.sensor_replies = {}
    FakeGateway.sensor_types = {}
    FakeGateway.request_hook = None
    FakeGateway.module_levels = {}
    FakeGateway.modules = [
        DiscoveredDevice(1, 5, lookup(0x0258), "Living Dimmer"),
        DiscoveredDevice(1, 10, lookup(0x0077), ""),
        DiscoveredDevice(4, 200, lookup(0x802D), "Plant Room RCU"),
    ]
    with (
        patch("custom_components.tis_control.TISGateway", FakeGateway),
        patch("custom_components.tis_control.config_flow.TISGateway", FakeGateway),
    ):
        yield FakeGateway


__all__ = ["FakeGateway", "OpCode"]


@pytest.fixture
async def vrf_sim(socket_enabled: None):
    """A simulated TIS-VRF-AC line on a local socket, in RTU framing (as a transparent converter)."""
    from tests.vrf_simulator import VrfSimulator  # noqa: PLC0415

    sim = VrfSimulator()
    await sim.start()
    yield sim
    await sim.stop()
