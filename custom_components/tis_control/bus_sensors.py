"""Sensors and dry contacts on the TIS bus: which read gives what, and how the replies are laid out.

Layouts are from "TIS Protocol for App Developers rev 3.3" unless noted. Every function here is pure apart
from async_probe, which only reads.

A decoded reply is a flat dict of fields: ``input_1`` ... (True = contact closed), ``input_1_nc`` (True when
the module says the contact is the normally-closed kind), ``motion``, ``occupancy``, ``temperature`` in °C,
``humidity`` in % and ``illuminance`` in lux.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
import re
from typing import Any

from tis_smartbus import Category, DiscoveredDevice, Telegram, TISGateway
from tis_smartbus.device_types import DeviceType

from .const import KIND_BINARY_SENSOR, KIND_SENSOR, MAX_PARALLEL_READS, READ_ATTEMPTS

Fields = dict[str, int | float | bool]


@dataclass(frozen=True, slots=True)
class Read:
    """One status read: what to send and which reply answers it."""

    opcode: int
    reply: int
    content: bytes = b""


READS: dict[str, Read] = {
    "multi": Read(0xDB00, 0xDB01),  # 10-function sensor: two contacts and motion
    "temperature": Read(0xDC00, 0xDC01),
    "inputs": Read(0x012C, 0x012D),  # digital inputs, also the TIS-BEE motion/occupancy sensor
    "room": Read(0xE0EC, 0xE0ED),  # AIR/BUS-ES sensors give their temperature in the climate status
    "health": Read(0x2024, 0x2025, b"\x14\x00"),  # air-quality sensor, as the TIS app reads it
}

AUTO_MULTI = 0x02CA  # the 10-function sensor's own announcement, the only one with a lux value
AUTO_INPUTS = (0xDC22, 0xE017)
AUTO_TEMPERATURE = 0xE3E5

_OK = 0xF8
_HEALTH = 0x14
# "Type" byte of an input: 0 normally open, 1 normally closed, 2 not set; seen on the motion/occupancy
# sensor: 3 is its movement detector and 4 its occupancy output.
_NORMALLY_CLOSED = 1
_MOVEMENT = 3
_OCCUPANCY = 4
# A room is not hotter than this; one model answers 0xAE where others put the temperature.
_MAX_ROOM_TEMPERATURE = 60


def _decode_inputs(content: bytes) -> Fields:
    """[count, type x count, status x count]. A contact's status is 1 when open, 0 when closed."""
    count = content[0] if content else 0
    if not count or len(content) < 1 + 2 * count:
        return {}
    out: Fields = {}
    for number in range(1, count + 1):
        kind, status = content[number], content[count + number]
        if kind == _MOVEMENT:
            out["motion"] = status == 1
        elif kind == _OCCUPANCY:
            out["occupancy"] = status == 1
        else:
            out[f"input_{number}"] = status == 0
            out[f"input_{number}_nc"] = kind == _NORMALLY_CLOSED
    return out


def _room(celsius: int) -> Fields:
    return {"temperature": celsius} if celsius <= _MAX_ROOM_TEMPERATURE else {}


def decode(opcode: int, content: bytes) -> Fields:
    """The fields carried by a reply or an announcement, empty for anything else."""
    size = len(content)
    if opcode == 0xDB01 and size >= 4:
        # Unlike the digital inputs below, 1 means closed here.
        return {"input_1": content[0] == 1, "input_2": content[1] == 1, "motion": content[3] == 1}
    if opcode == AUTO_MULTI and size >= 8 and content[0] == 2:
        return {
            "input_1": content[3] == 1,
            "input_1_nc": content[1] == _NORMALLY_CLOSED,
            "input_2": content[4] == 1,
            "input_2_nc": content[2] == _NORMALLY_CLOSED,
            "motion": content[5] == 1,
            "illuminance": content[6] << 8 | content[7],
        }
    if opcode == 0xDC01 and size >= 2 and content[0] in (0, 1):
        return {"temperature": round((content[1] - 32) * 5 / 9, 1) if content[0] else content[1]}
    if opcode == 0x012D and size >= 2 and content[0] == _OK:
        return _decode_inputs(content[1:])
    if opcode in AUTO_INPUTS:
        return _decode_inputs(content)
    if opcode == AUTO_TEMPERATURE and size == 2 and content[0] == 0:
        return _room(content[1])
    if opcode == 0xE0ED and size == 10:
        return _room(content[4])
    if opcode == 0x2025 and size >= 15 and content[0] == _HEALTH and content[2] == _OK:
        return {"temperature": content[13], "humidity": content[14]}
    return {}


_HAS_INPUTS = re.compile(r"RCU|ZONE|\dZ\b|\d-?IN$|DRY", re.IGNORECASE)
_ANY = (Category.SENSOR, Category.INPUT, Category.OTHER)
_HEALTH_TYPES = (0x8022, 0x8134)


def reads_for(dtype: DeviceType) -> tuple[str, ...]:
    """The reads worth trying on a module of this type, so a big site is not asked for everything."""
    if dtype.category in (Category.AUDIO, Category.GATEWAY) or "VRF" in dtype.model.upper():
        return ()
    if dtype.code in _HEALTH_TYPES:
        return ("health",)
    if dtype.category in _ANY:
        return ("multi", "temperature", "inputs", "room")
    if dtype.category is Category.PANEL or _HAS_INPUTS.search(dtype.model):
        return ("inputs",)
    return ()


# A module that answers the first read of a pair is not asked the second: both give the same fields.
_COVERED_BY = {"inputs": "multi", "room": "temperature"}


async def async_read(gateway: TISGateway, address: tuple[int, int], name: str) -> Fields | None:
    """Do one named read. None when the module did not answer."""
    read = READS[name]
    for _ in range(READ_ATTEMPTS):
        reply = await gateway.request(read.opcode, *address, read.content, read.reply, 1.0)
        if reply is not None:
            return decode(reply.opcode, reply.content)
    return None


async def async_probe(gateway: TISGateway, modules: Iterable[DiscoveredDevice]) -> list[dict[str, Any]]:
    """Ask each module for its sensors and contacts (read-only) and describe what answered."""
    slots = asyncio.Semaphore(MAX_PARALLEL_READS)
    # The light level cannot be asked for: only modules heard announcing one get that sensor.
    with_lux: set[tuple[int, int]] = set()

    def listen(tel: Telegram) -> None:
        if tel.opcode == AUTO_MULTI:
            with_lux.add(tel.source)

    async def probe(module: DiscoveredDevice) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        answered: set[str] = set()
        async with slots:
            for name in reads_for(module.device_type):
                if _COVERED_BY.get(name) in answered:
                    continue
                fields = await async_read(gateway, module.address, name)
                if not fields:
                    continue
                answered.add(name)
                found += [_spec(module, name, field) for field in fields if not field.endswith("_nc")]
                if name == "multi" and module.address in with_lux:
                    found.append(_spec(module, name, "illuminance"))
        return found

    remove = gateway.add_listener(listen)
    try:
        results = await asyncio.gather(*(probe(module) for module in modules))
    finally:
        remove()
    return [spec for specs in results for spec in specs]


def _spec(module: DiscoveredDevice, read: str, field: str) -> dict[str, Any]:
    subnet, device = module.address
    numeric = field in ("temperature", "humidity", "illuminance")
    return {
        "id": f"{subnet}_{device}_{field}",
        "name": field.replace("_", " ").capitalize(),
        "type": KIND_SENSOR if numeric else KIND_BINARY_SENSOR,
        "subnet": subnet,
        "device": device,
        "module": module.name or f"{module.device_type.model} {subnet}.{device}",
        "model": module.device_type.model,
        "read": read,
        "field": field,
    }


def merge(devices: list[dict[str, Any]], sensors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add sensors to a device list, skipping known ones and keeping the module names already in use."""
    known = {d["id"] for d in devices}
    modules = {(d["subnet"], d["device"]): d for d in reversed(devices)}
    out = list(devices)
    for spec in sensors:
        if spec["id"] in known:
            continue
        if (same := modules.get((spec["subnet"], spec["device"]))) is not None:
            spec = {k: v for k, v in spec.items() if k not in ("module", "model")}
            spec |= {k: same[k] for k in ("module", "model") if k in same}
        out.append(spec)
    return out
