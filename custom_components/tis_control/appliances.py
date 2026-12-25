"""Air purifier, dehumidifier and floor heating: how each reports its state and takes a command.

Pure functions; the hub does the talking.
"""

from __future__ import annotations

from tis_smartbus import OpCode

Fields = dict[str, int | float | bool]

OPTION, OPTION_REPLY = 0x2024, 0x2025
STATE = 0x16
SET = 0x17
_OK = 0xF8
_PURIFIER = 0xA8
_DEHUMIDIFIER = 0x03

# The functions both machines take one at a time: [17, function, value].
POWER = 0x01
PURIFIER_MODE, PURIFIER_FAN, PURIFIER_ION, PURIFIER_UV = 0x03, 0x04, 0x06, 0x08
DRY_HUMIDITY, DRY_FAN, DRY_MODE, DRY_ION, DRY_LOCK = 0x03, 0x04, 0x05, 0x0A, 0x10

PURIFIER_MODES = ("auto", "sleep", "turbo", "manual")
PURIFIER_MANUAL = 3
PURIFIER_SPEEDS = 8  # sent as 0-7; 8 and 9 are what the turbo and sleep modes run at
DRY_MODES = ("dry", "manual", "sleep", "auto")
DRY_TARGETS = (10, 40, 50, 60, 70)  # % relative humidity, by the value sent


def decode_machine(content: bytes) -> Fields:
    """The state of a purifier or a dehumidifier; empty for any other option reply."""
    if len(content) >= 15 and content[0] == STATE and content[1] == _PURIFIER:
        return {
            "power": content[2] == 1,
            "mode": content[3],
            "fan": content[4],
            "ion": content[5] == 1,
            "uv": content[6] == 1,
            "pm25": content[12] << 8 | content[13],
            "filter_life": content[14],
        }
    if len(content) >= 11 and content[0] == STATE and content[1] == _DEHUMIDIFIER:
        return {
            "power": content[2] == 1,
            "mode": content[3],
            "fan": content[4],
            "ion": content[5] == 1,
            "target_humidity": content[6],
            "child_lock": content[7] == 1,
            "humidity": content[8],
            "tank_full": content[10] != 1,
        }
    return {}


def machine_command(function: int, value: int) -> bytes:
    return bytes([SET, function, value])


def machine_accepted(content: bytes) -> bool:
    return len(content) >= 3 and content[0] == SET and content[2] == _OK


FLOOR_STATE, FLOOR_STATE_REPLY = 0x1944, 0x1945
_FLOOR_ZONE = 0x2E  # panel-control type that addresses one zone of a module with several


def floor_request(zone: int) -> bytes:
    """The first zone is asked for without a number."""
    return bytes([zone]) if zone else b""


def decode_floor(content: bytes, zone: int) -> Fields:
    """[°F?, room, power, program 1-4, setpoint of each program], after the zone number except in the first."""
    if zone:
        if content[:1] != bytes([zone]):
            return {}
        content = content[1:]
    if len(content) < 5 or content[0] > 1 or content[2] > 1 or not 1 <= content[3] <= 4:
        return {}
    setpoint = 3 + content[3]
    if len(content) <= setpoint:
        return {}
    key = f"floor_{zone}"
    fields: Fields = {
        f"{key}_fahrenheit": content[0] == 1,
        f"{key}_power": content[2] == 1,
        f"{key}_target": content[setpoint],
    }
    room = content[1] - 256 if content[1] > 127 else content[1]
    if -40 <= room <= (126 if content[0] else 60):
        fields[f"{key}_room"] = room
    return fields


def floor_power(zone: int, on: bool) -> bytes:
    return bytes([_FLOOR_ZONE, zone + 1, 3, on]) if zone else bytes([0x14, on, 0, 0, 1])


def floor_target(zone: int, degrees: int) -> bytes:
    return bytes([_FLOOR_ZONE, zone + 1, 4, degrees]) if zone else bytes([0x18, degrees, 0, 0, 1])


# A curtain motor, projector lift or roller motor: [motor, action, 0, 0, button].
MOTOR_OPEN = b"\x01\x01\x00\x00\x01"
MOTOR_STOP = b"\x01\x00\x00\x00\x02"
MOTOR_CLOSE = b"\x01\x02\x00\x00\x03"
MOTOR = OpCode.CURTAIN
