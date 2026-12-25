"""The radio of a TIS bus audio module."""

from __future__ import annotations

from typing import Any

CONTROL, REPLY = 0x2012, 0x2013
STATE = b"\x05"  # answered with several replies in a row, each [21, source, what, ...]
PLAY, STOP = b"\x01\x01\x00", b"\x01\x00\x00"
RADIO = 0x04
_REPORT = 0x21
_END = b"\x03"


def volume(percent: int) -> bytes:
    return bytes([0x04, percent])


def station(number: int) -> bytes:
    return bytes([0x0C, 0xA0, number])


def _text(raw: bytes) -> str:
    return raw.replace(b"\x02", b"").decode("utf-8", "ignore").strip("\0 ")


def decode(content: bytes) -> dict[str, Any]:
    if len(content) < 3 or content[0] != _REPORT:
        return {}
    fields: dict[str, Any] = {"audio_source": content[1]}
    what, value = content[2], content[3:]
    if what == 0x04 and value and value[0] <= 100:
        fields["audio_volume"] = value[0]
    elif content[1] == RADIO and what == 0x80:
        fields["radio_name"] = _text(value.split(_END)[0])
    elif content[1] == RADIO and what == 0x81:
        number, _, total = _text(value.split(_END)[0]).partition("/")
        if number.isdigit() and total.isdigit():
            fields |= {"radio_station": int(number), "radio_stations": int(total)}
    return fields
