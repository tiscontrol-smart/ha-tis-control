"""The status frame of a TIS HVAC module (HVAC6-3A-T), as read and set on a real one (firmware V4.16a).

Pure functions; the hub does the talking.
"""

from __future__ import annotations

from dataclasses import dataclass

from tis_smartbus import PanelType

DEVICE_TYPE = 0x0077
MODEL = "HVAC6-3A-T"

STATUS, STATUS_REPLY = 0xE0EC, 0xE0ED
SET, SET_REPLY = 0xE0EE, 0xE0EF
# "Stand Alone" setting. Without it the module accepts commands and reports the new state, but its outputs
# do not move: it leaves them to a paired wall panel.
OPTION, OPTION_REPLY = 0x2024, 0x2025
STAND_ALONE_READ = b"\x46"
# The module's temperature broadcast setting, whose last byte is the unit of every temperature in the status
# frame. (E120 also tells a unit, but on a real module the numbers did not follow it.) Only read: changing the
# unit resets the module's setpoints.
UNIT, UNIT_REPLY = 0xE0F8, 0xE0F9
UNIT_SET_REPLY = 0xE0FB
# The lowest and highest setpoint of each mode, in the module's unit. It does not answer a command with a
# setpoint outside them.
LIMITS, LIMITS_REPLY = 0x1900, 0x1901
LIMITS_READ = b"\x00"
SETPOINTS = (PanelType.COOL_SETPOINT, PanelType.HEAT_SETPOINT, PanelType.AUTO_SETPOINT)
_STAND_ALONE_REPLIES = (0x46, 0x47)

_OK = 0xF8
_SIZE = 10
# What the module answers without a temperature sensor, and what a room can be in each unit.
_NO_SENSOR = 127
_ROOM_CELSIUS = range(-40, 61)
_ROOM_FAHRENHEIT = range(-40, 127)


@dataclass(frozen=True, slots=True)
class Status:
    """What the module reports: the same fields a wall panel announces, plus two only found here."""

    fields: dict[PanelType, int]
    fourth: int  # the setpoint of the dry mode, which only thermostats use; otherwise sent back as read
    room: int  # as sent, see room_temperature
    demand: int | None  # what the module calls for now, as (mode << 4 | fan speed); None when not told


def decode_status(opcode: int, content: bytes) -> Status | None:
    """[power, cool, mode and fan, 1, room, heat, demand, auto, fourth, 0], after F8 (and F8 00) in some replies.

    The reply to a command still carries the demand from before it, so there it is left out.
    """
    if opcode not in (STATUS_REPLY, SET_REPLY) or len(content) < _SIZE:
        return None
    head, body = content[:-_SIZE], content[-_SIZE:]
    if head not in (b"", b"\xf8", b"\xf8\x00"):
        return None
    room = body[4] - 256 if body[4] > 127 else body[4]
    return Status(
        fields={
            PanelType.AC_POWER: body[0],
            PanelType.COOL_SETPOINT: body[1],
            PanelType.MODE: body[2] >> 4,
            PanelType.FAN_SPEED: body[2] & 0x0F,
            PanelType.HEAT_SETPOINT: body[5],
            PanelType.AUTO_SETPOINT: body[7],
        },
        fourth=body[8],
        room=room,
        demand=body[6] if opcode == STATUS_REPLY else None,
    )


def room_temperature(status: Status, fahrenheit: bool) -> int | None:
    """The room temperature in the module's own unit, None when it has no sensor."""
    valid = _ROOM_FAHRENHEIT if fahrenheit else _ROOM_CELSIUS
    return status.room if status.room != _NO_SENSOR and status.room in valid else None


def encode_set(fields: dict[PanelType, int], fourth: int) -> bytes:
    """The whole state in one frame: the module has no command for a single field."""
    return bytes(
        [
            fields[PanelType.AC_POWER],
            fields[PanelType.COOL_SETPOINT],
            fields[PanelType.MODE] << 4 | fields[PanelType.FAN_SPEED],
            1,
            fields[PanelType.HEAT_SETPOINT],
            fields[PanelType.AUTO_SETPOINT],
            fourth,
            0,
        ]
    )


def accepted(content: bytes) -> bool:
    return content[:1] == bytes([_OK])


def decode_fahrenheit(opcode: int, content: bytes) -> bool | None:
    """Whether the module counts in °F: [broadcast on, subnet, device, seconds, 0 or 1]."""
    if opcode != UNIT_REPLY or len(content) != 5 or content[4] not in (0, 1):
        return None
    return content[4] == 1


def decode_limits(opcode: int, content: bytes) -> dict[PanelType, tuple[int, int]]:
    """[F8, 00, then low and high for cool, heat, auto and the fourth setpoint]; empty for anything else."""
    if opcode != LIMITS_REPLY:
        return {}
    if len(content) == 9:  # some thermostats leave out the first two bytes
        content = bytes([_OK, 0]) + content
    if len(content) not in (10, 11) or content[0] != _OK or content[1] != 0:
        return {}
    pairs = zip(SETPOINTS, content[2::2], content[3::2], strict=False)
    return {kind: (low, high) for kind, low, high in pairs if low < high}


def decode_stand_alone(opcode: int, content: bytes) -> bool | None:
    """[46 or 47, flag, F8]; None for any other option's reply."""
    if opcode == OPTION_REPLY and len(content) == 3 and content[0] in _STAND_ALONE_REPLIES and content[2] == _OK:
        return content[1] == 1
    return None
