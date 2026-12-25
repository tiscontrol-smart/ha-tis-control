"""Devices paired with a TIS Zigbee gateway: lights, curtains and security sensors.

The gateway keeps one numbered record per device and reports the state of a whole kind of device in one
read, in pages. Records are read once, for the device's name; after that only the states are.
"""

from __future__ import annotations

from typing import Any

from tis_smartbus import TISGateway

from .const import (
    KIND_BINARY_SENSOR,
    KIND_COVER,
    KIND_LIGHT,
    KIND_SENSOR,
    READ_ATTEMPTS,
)

Fields = dict[str, Any]

OPTION, OPTION_REPLY = 0x2024, 0x2025
_STATUS, _RECORD = 0x73, 0x7B
_OK = 0xF8
_ALL = b"\xff\xff"
_UNUSED = 255  # a channel or curtain number that was not given out

# Read name -> kind of device.
READS = {"zigbee_lights": 0x10, "zigbee_sensors": 0x20, "zigbee_curtains": 0x40}
_LIGHTS, _SENSORS, _CURTAINS = READS.values()
_SHORTEST = {_LIGHTS: 11, _SENSORS: 11, _CURTAINS: 8}

# Lights: [channel, level, hue or colour temperature, 0, saturation]
LIGHT, LIGHT_REPLY = 0x2034, 0x2035
ON_OFF, DIMMABLE, COLOUR, TEMPERATURE = 1, 2, 3, 4
COLOUR_SCALE = 254  # of hue and saturation
WARMEST, COLDEST = 2700, 6500  # colour temperature, sent as 100 ... 0

# Curtains: a move is [number, 1 open / 0 stop / 2 close, 0, 0, 0], a position [number, percent open, 0, 0].
MOVE, MOVE_REPLY = 0xE3E0, 0xE3E1
POSITION, POSITION_REPLY = 0x0031, 0x0032
STOP, OPEN, CLOSE = 0, 1, 2

# Sensor type -> the binary-sensor class it is shown as.
SENSOR_CLASSES = {1: "door", 2: "motion", 3: "smoke", 4: "moisture", 6: "gas"}
_ALARM, _TAMPER, _NOT_HEARD = 1, 2, 0xFF


def _items(content: bytes) -> tuple[int, list[bytes]]:
    """Split a status page [73, kind, record, page, pages, count, items...] into its items."""
    if len(content) < 8 or content[0] != _STATUS or content[1] not in _SHORTEST or not content[6]:
        return 0, []
    kind, count = content[1], content[6]
    size, rest = divmod(len(content) - 7, count)
    # Firmware versions differ in how much follows the fields used here.
    if rest or size < _SHORTEST[kind]:
        return 0, []
    return kind, [content[at : at + size] for at in range(7, len(content), size)]


def decode_status(content: bytes) -> Fields:
    """The state of every device in a status page, as ``zb<record>_<what>``."""
    kind, items = _items(content)
    fields: Fields = {}
    for item in items:
        key = f"zb{item[0] << 8 | item[1]}"
        if kind == _LIGHTS:
            online, on, level, hue, saturation = item[6:11]
            fields |= {
                f"{key}_online": online == 1,
                f"{key}_level": min(level, 100) if on else 0,
                f"{key}_hue": hue,
                f"{key}_saturation": saturation,
            }
        elif kind == _CURTAINS:
            if item[6] <= 100:
                fields[f"{key}_position"] = item[6]
        else:
            heard = [flag for flag in item[6:10] if flag != _NOT_HEARD]
            if heard:
                fields[f"{key}_alarm"] = _ALARM in heard
                fields[f"{key}_tamper"] = _TAMPER in heard
            if item[10] <= 100:
                fields[f"{key}_battery"] = item[10]
    return fields


async def _async_pages(gateway: TISGateway, address: tuple[int, int], kind: int) -> list[bytes] | None:
    """Every status page of one kind of device. None when the gateway did not answer all of them."""
    pages: list[bytes] = []
    total = 1
    while len(pages) < total:
        ask = bytes([_STATUS, kind, *_ALL, len(pages)])
        for _ in range(READ_ATTEMPTS):
            reply = await gateway.request(OPTION, *address, ask, OPTION_REPLY, 1.0)
            # The gateway answers other questions with the same code.
            if reply is not None and reply.content[:5] == ask and len(reply.content) >= 7:
                break
        else:
            return None
        total = reply.content[5]
        pages.append(reply.content)
    return pages


async def async_read(gateway: TISGateway, address: tuple[int, int], name: str) -> Fields | None:
    """Read the state of every light, sensor or curtain of a gateway."""
    pages = await _async_pages(gateway, address, READS[name])
    if pages is None:
        return None
    return {field: value for page in pages for field, value in decode_status(page).items()}


async def _async_name(gateway: TISGateway, address: tuple[int, int], record: bytes) -> str:
    ask = bytes([_RECORD]) + record
    for _ in range(READ_ATTEMPTS):
        reply = await gateway.request(OPTION, *address, ask, OPTION_REPLY, 1.0)
        if reply is not None and reply.content[:4] == ask + bytes([_OK]):
            return reply.content[6:16].split(b"\0")[0].decode("utf-8", "ignore").strip()
    return ""


async def async_probe(gateway: TISGateway, address: tuple[int, int]) -> list[dict[str, Any]]:
    """Describe the devices paired with a gateway. Only reads."""
    found: list[dict[str, Any]] = []
    for read, kind in READS.items():
        for page in await _async_pages(gateway, address, kind) or ():
            for item in _items(page)[1]:
                record, sort, number = item[0] << 8 | item[1], item[4] & 0x0F, item[5]
                if kind != _SENSORS and number == _UNUSED:
                    continue  # it cannot be reached until it has been given a number
                name = await _async_name(gateway, address, item[:2]) or f"Zigbee device {record}"
                common = {"id": f"zb{record}", "name": name, "read": read, "zigbee": record}
                if kind == _LIGHTS:
                    found.append({**common, "type": KIND_LIGHT, "channel": number, "light": sort})
                elif kind == _CURTAINS:
                    found.append({**common, "type": KIND_COVER, "channel": number})
                else:
                    if sort in SENSOR_CLASSES:
                        found.append({**common, "type": KIND_BINARY_SENSOR, "field": f"zb{record}_alarm",
                                      "class": SENSOR_CLASSES[sort]})
                    if item[10] <= 100:
                        found.append({**common, "id": f"zb{record}_battery", "name": f"{name} battery",
                                      "type": KIND_SENSOR, "field": f"zb{record}_battery"})
    return found


def light_accepted(channel: int, content: bytes) -> bool:
    return content[:2] == bytes([_OK, channel])


def position_accepted(number: int, content: bytes) -> bool:
    return content[:2] == bytes([number, _OK])


def move_accepted(number: int, content: bytes) -> bool:
    return content[:1] == bytes([number])
