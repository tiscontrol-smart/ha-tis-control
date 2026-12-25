"""Arming mode of the areas of a TIS security module."""

from __future__ import annotations

STATE, STATE_REPLY = 0x011E, 0x011F  # [area] -> [area, mode]
SET, SET_REPLY = 0x0104, 0x0105  # [area, mode, 0, 0] -> [area, mode], also heard when someone else sets it

VACATION, AWAY, NIGHT, NIGHT_WITH_GUEST, DAY, DISARMED = range(1, 7)
AREAS = 8

# Products with one area, and the security module with all eight. On a Zigbee gateway it is a side function.
ONE_AREA = (0x80A7,)
GATEWAYS = (0x807A, 0x80AF, 0x80B5)
ALL_AREAS = (0x0BE9,)


def decode(content: bytes) -> dict[str, int]:
    if len(content) < 2 or not 1 <= content[0] <= AREAS or content[1] > DISARMED:
        return {}
    return {f"area_{content[0]}": content[1] or DISARMED}
