"""Sensors and dry contacts on the TIS bus: which read gives what, and how the replies are laid out.

Layouts are from "TIS Protocol for App Developers rev 3.3" unless noted. Every function here is pure apart
from async_probe, which only reads.

A decoded reply is a flat dict of fields: ``input_1`` ... (True = contact closed), ``input_1_nc`` (True when
the module says the contact is the normally-closed kind), ``motion``, ``occupancy``, ``temperature`` in °C,
``humidity`` in %, ``illuminance`` in lux, and what sensor.py and binary_sensor.py list for air quality,
weather, energy meters and the two air machines.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
import math
from dataclasses import dataclass
import re
import struct
from typing import Any

from tis_smartbus import Category, DiscoveredDevice, TISGateway
from tis_smartbus.device_types import DeviceType

from . import appliances, audio, products, security, zigbee
from .const import (
    KIND_ALARM,
    KIND_BINARY_SENSOR,
    KIND_FAN,
    KIND_HUMIDIFIER,
    KIND_MEDIA_PLAYER,
    KIND_OPTION,
    KIND_SENSOR,
    MAX_PARALLEL_READS,
    READ_ATTEMPTS,
)

Fields = dict[str, int | float | bool | str]


@dataclass(frozen=True, slots=True)
class Read:
    """One status read: what to send and which reply answers it."""

    opcode: int
    reply: int
    content: bytes = b""
    zone: int | None = None  # a floor-heating zone, whose reply only makes sense next to the question
    field: str | None = None  # what the reply must contain, where a module may answer for another part


_TRV = 0x6F  # one radiator valve of the valve gateway
TRVS = 16

READS: dict[str, Read] = {
    "multi": Read(0xDB00, 0xDB01),  # 10-function sensor: two contacts and motion
    "temperature": Read(0xDC00, 0xDC01),
    "inputs": Read(0x012C, 0x012D),  # digital inputs, also the TIS-BEE motion/occupancy sensor
    "room": Read(0xE0EC, 0xE0ED),  # AIR/BUS-ES sensors give their temperature in the climate status
    "health": Read(0x2024, 0x2025, b"\x14\x00"),  # air-quality sensor, as the TIS app reads it
    "temperatures": Read(0xE3E7, 0xE3E8, b"\x00"),  # panels and temperature modules, one byte per probe
    "weather": Read(0x2020, 0x2021, b"\x04\x00"),
    "wind_unit": Read(0x2020, 0x2021, b"\x10\x00"),
    "meter": Read(0x2010, 0x2011, b"\x01"),
    "energy": Read(0x2010, 0x2011, b"\x03"),
    "purifier": Read(appliances.OPTION, appliances.OPTION_REPLY, bytes([appliances.STATE])),
    "dehumidifier": Read(appliances.OPTION, appliances.OPTION_REPLY, bytes([appliances.STATE])),
    **{
        f"floor_{zone}": Read(
            appliances.FLOOR_STATE, appliances.FLOOR_STATE_REPLY, appliances.floor_request(zone), zone
        )
        for zone in range(6)
    },
    **{
        f"area_{area}": Read(security.STATE, security.STATE_REPLY, bytes([area]), field=f"area_{area}")
        for area in range(1, security.AREAS + 1)
    },
    "audio": Read(audio.CONTROL, audio.REPLY, audio.STATE),
    **{
        f"trv_{valve}": Read(0x2024, 0x2025, bytes([_TRV, valve - 1]), field=f"temperature_{valve}")
        for valve in range(1, TRVS + 1)
    },
}

ZIGBEE_GATEWAY = 0x807A  # the only one whose paired devices can be controlled so far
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


_AIR_LEVELS = {"co2_level": 31, "voc_level": 32, "co_level": 33}


def _decode_temperatures(content: bytes) -> Fields:
    """[°F?, one signed byte per probe]. A probe that is not connected reads far below any real place."""
    if len(content) < 2 or content[0] > 1:
        return {}
    probes: Fields = {}
    for number, raw in enumerate(content[1:], 1):
        degrees = raw - 256 if raw > 127 else raw
        celsius = round((degrees - 32) * 5 / 9, 1) if content[0] else degrees
        if -40 <= celsius <= 100:
            probes[f"temperature_{number}"] = celsius
    return {"temperature": probes["temperature_1"]} if len(content) == 2 and probes else probes


def _float(content: bytes, at: int, low: float, high: float) -> float | None:
    """A big-endian float, or None when it is no reading: a misread one is usually absurdly large."""
    if len(content) < at + 4:
        return None
    value: float = struct.unpack_from(">f", content, at)[0]
    return value if math.isfinite(value) and low <= value <= high else None


def _decode_weather(content: bytes) -> Fields:
    if len(content) >= 3 and content[0] == 0x10 and content[1] == _OK and content[2] in (1, 2, 3):
        return {"wind_unit": content[2]}
    if len(content) < 13 or content[0] != 0x04 or content[2] != _OK:
        return {}
    fields: Fields = {}
    if (temperature := _float(content, 4, -60, 80)) is not None:
        fields["temperature"] = round(temperature, 1)
    if content[8] <= 100:
        fields["humidity"] = content[8]
    if (wind := _float(content, 9, 0, 400)) is not None:
        fields["wind_speed"] = round(wind, 1)
    # One bit per compass point from north, clockwise; two neighbours together mean between them.
    points = [n * 45 for n in range(8) if content[3] >> n & 1]
    if points and len(points) <= 2:
        first, last = points[0], points[-1]
        fields["wind_direction"] = ((first + last + (360 if last - first > 180 else 0)) / 2) % 360
    if len(content) >= 24:
        fields["uv_index"] = content[23]
    return fields


def _decode_trv(content: bytes) -> Fields:
    """One radiator valve, which only counts when it is in use."""
    if len(content) < 43 or content[2] != _OK or content[8] != 1 or content[7] >= TRVS:
        return {}
    valve = content[7] + 1
    return {
        f"setpoint_{valve}": content[40],
        f"temperature_{valve}": content[41],
        f"battery_voltage_{valve}": content[42] / 10,
    }


def _decode_meter(content: bytes) -> Fields:
    """[1, F8, volts, amperes, watts, ...] or [3, F8, kWh, ...], all floats."""
    if len(content) < 6 or content[1] != _OK:
        return {}
    layout: dict[str, tuple[int, float, float]] = {}
    if content[0] == 0x01:
        layout = {"voltage": (2, 0, 1000), "current": (6, 0, 10000), "power": (10, -5e6, 5e6)}
    elif content[0] == 0x03:
        layout = {"energy": (2, 0, 1e9)}
    values = {name: _float(content, *where) for name, where in layout.items()}
    return {name: round(value, 2) for name, value in values.items() if value is not None}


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
        fields: Fields = {"temperature": content[13], "humidity": content[14]}
        # Levels from 1 (good) to 5; 0 while the sensor warms up or does not have that part.
        fields.update(
            {name: content[at] for name, at in _AIR_LEVELS.items() if size > at and 1 <= content[at] <= 5}
        )
        return fields
    if opcode == zigbee.OPTION_REPLY and content[:1] == b"\x73":
        return zigbee.decode_status(content)
    if opcode == 0x2025 and content[:1] == bytes([_TRV]):
        return _decode_trv(content)
    if opcode in (security.STATE_REPLY, security.SET_REPLY):
        return security.decode(content)
    if opcode == audio.REPLY:
        return audio.decode(content)
    if opcode == appliances.OPTION_REPLY:
        return appliances.decode_machine(content)
    if opcode == 0xE3E8:
        return _decode_temperatures(content)
    if opcode == 0x2021:
        return _decode_weather(content)
    if opcode == 0x2011:
        return _decode_meter(content)
    return {}


_HAS_INPUTS = re.compile(r"RCU|ZONE|\dZ\b|\d-?IN$|DRY", re.IGNORECASE)
_ANY = (Category.SENSOR, Category.INPUT, Category.OTHER)
_HEALTH_TYPES = (0x8022, 0x8134, 0x8149)
# Products whose reads are known outright, instead of trying what their category might answer.
_READS_OF: dict[int, tuple[str, ...]] = {
    **dict.fromkeys(_HEALTH_TYPES, ("health",)),
    0x8057: ("weather", "wind_unit"),
    0x8060: ("meter", "energy"),
    0x8145: ("purifier",),
    0x8147: ("dehumidifier",),
    0x802F: ("temperatures",),
    0x8050: ("audio",),
    0x8062: tuple(f"trv_{valve}" for valve in range(1, TRVS + 1)),
    **dict.fromkeys(security.GATEWAYS, ("area_1",)),
    **dict.fromkeys(security.ONE_AREA, ("inputs", "area_1")),
    **dict.fromkeys(security.ALL_AREAS, tuple(f"area_{area}" for area in range(1, security.AREAS + 1))),
    0x801D: ("temperatures",),
    # Panels with a temperature probe; the ones with contacts as well.
    **dict.fromkeys(
        (0x8015, 0x8024, 0x8025, 0x8026, 0x8043, 0x804C, 0x8053, 0x807E, 0x807F, 0x8080, 0x808B, 0x808C,
         0x808D, 0x8093),
        ("temperatures",),
    ),
    **dict.fromkeys((0x8017, 0x8018, 0x8019), ("inputs", "temperatures")),
}


def reads_for(dtype: DeviceType) -> tuple[str, ...]:
    """The reads worth trying on a module of this type, so a big site is not asked for everything."""
    if (known := _READS_OF.get(dtype.code)) is not None:
        return known
    if dtype.category in (Category.AUDIO, Category.GATEWAY) or "VRF" in dtype.model.upper():
        return ()
    if dtype.category in _ANY:
        return ("multi", "temperature", "inputs", "room")
    if dtype.category is Category.PANEL or _HAS_INPUTS.search(dtype.model):
        return ("inputs",)
    return ()


# A module that answers the first read of a pair is not asked the second: both give the same fields.
_COVERED_BY = {"inputs": "multi", "room": "temperature"}


async def async_read(gateway: TISGateway, address: tuple[int, int], name: str) -> Fields | None:
    """Do one named read. None when the module did not answer."""
    if name in zigbee.READS:
        return await zigbee.async_read(gateway, address, name)
    read = READS[name]
    for _ in range(READ_ATTEMPTS):
        reply = await gateway.request(read.opcode, *address, read.content, read.reply, 1.0)
        if reply is not None and read.zone is not None:
            return appliances.decode_floor(reply.content, read.zone)
        if reply is not None:
            fields = decode(reply.opcode, reply.content)
            return fields if read.field is None or read.field in fields else {}
    return None


async def async_probe(gateway: TISGateway, modules: Iterable[DiscoveredDevice]) -> list[dict[str, Any]]:
    """Ask each module for its sensors and contacts (read-only) and describe what answered."""
    slots = asyncio.Semaphore(MAX_PARALLEL_READS)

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
                found += [_spec(module, name, field) for field in fields if _shown(field, name)]
                found += [{**_spec(module, name, spec["id"]), **spec, "id": f"{module.subnet}_{module.device}_{spec['id']}"}
                          for spec in _MACHINES.get(name, ())]
                if name.startswith("area_"):
                    found.append(_area(module, name))
                if name == "multi":
                    # Cannot be asked for: the sensor announces it together with each change of motion.
                    found.append(_spec(module, name, "illuminance"))
            if module.device_type.code == ZIGBEE_GATEWAY:
                base = _spec(module, "", "")
                found += [
                    {**base, **spec, "id": f"{module.subnet}_{module.device}_{spec['id']}"}
                    for spec in await zigbee.async_probe(gateway, module.address)
                ]
        return found

    results = await asyncio.gather(*(probe(module) for module in modules))
    return [spec for specs in results for spec in specs]


# The controls that come with a machine's state read, next to its sensors.
_MACHINES: dict[str, tuple[dict[str, Any], ...]] = {
    "purifier": (
        {"id": "purifier", "name": "Air purifier", "type": KIND_FAN},
        {"id": "ion", "name": "Ioniser", "type": KIND_OPTION, "field": "ion", "function": appliances.PURIFIER_ION},
        {"id": "uv", "name": "UV light", "type": KIND_OPTION, "field": "uv", "function": appliances.PURIFIER_UV},
    ),
    "audio": ({"id": "player", "name": "Audio player", "type": KIND_MEDIA_PLAYER},),
    "dehumidifier": (
        {"id": "dehumidifier", "name": "Dehumidifier", "type": KIND_HUMIDIFIER},
        {"id": "ion", "name": "Ioniser", "type": KIND_OPTION, "field": "ion", "function": appliances.DRY_ION},
        {"id": "child_lock", "name": "Child lock", "type": KIND_OPTION, "field": "child_lock",
         "function": appliances.DRY_LOCK},
    ),
}
_MACHINE_SENSORS = ("pm25", "filter_life", "humidity", "tank_full")
_BINARY = re.compile(r"input_\d+|motion|occupancy|tank_full")
_NAMES = {"pm25": "PM2.5", "co2_level": "CO2 level", "voc_level": "VOC level", "co_level": "CO level", "uv_index": "UV index"}


def _shown(field: str, read: str) -> bool:
    """Whether a field is worth an entity of its own, rather than part of another one."""
    if read in _MACHINES:
        return field in _MACHINE_SENSORS
    return not field.startswith("area_") and not field.endswith("_nc") and field != "wind_unit"


def _area(module: DiscoveredDevice, name: str) -> dict[str, Any]:
    area = int(name.removeprefix("area_"))
    return {
        **_spec(module, name, name),
        "name": f"Security area {area}" if module.device_type.code in security.ALL_AREAS else "Security",
        "type": KIND_ALARM,
        "area": area,
        "enabled": area == 1 and module.device_type.code not in security.GATEWAYS,
    }


def _spec(module: DiscoveredDevice, read: str, field: str) -> dict[str, Any]:
    subnet, device = module.address
    return {
        "id": f"{subnet}_{device}_{field}",
        "name": _NAMES.get(field) or field.replace("_", " ").capitalize(),
        "type": KIND_BINARY_SENSOR if _BINARY.fullmatch(field) else KIND_SENSOR,
        "subnet": subnet,
        "device": device,
        "module": module.name or f"{products.model_of(module.device_type)} {subnet}.{device}",
        "model": products.model_of(module.device_type),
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
