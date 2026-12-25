"""What each TIS product offers beyond the plain dimmer, relay and HVAC modules the library knows.

Keyed by device-type code. A profile says what a product *can* have. What it *does* have is asked for with
read-only requests before any entity is made, because the same relays can be set up as lights, as curtains or
as an air conditioner's valve and fan, and those must not appear as free switches.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field

from tis_smartbus import Category, DiscoveredDevice, TISGateway
from tis_smartbus.device_types import DeviceType

from . import hvac
from .const import MAX_PARALLEL_READS, READ_ATTEMPTS

OUTPUT_MODE, OUTPUT_MODE_REPLY = 0xA10D, 0xA10E
PAIRS, PAIRS_REPLY = 0xDC23, 0xDC24
FLOOR_LIMITS, FLOOR_LIMITS_REPLY = 0xA13E, 0xA13F

# Output mode of a panel with relays -> how many curtains its first relays drive, two relays each; the rest
# are free. Every other mode gives the relays to an air conditioner.
CURTAINS_IN_MODE = {1: 0, 4: 1, 13: 2, 15: 3, 20: 4}

# On a module that also drives DALI lamps, channels 1-64 are the lamps and the relays start here.
_DALI_LAMPS = tuple(range(1, 65))
_DALI_RELAY_OFFSET = 70

# The fan output of a panel has this channel number, whatever its firmware.
PANEL_FAN = 70


@dataclass(frozen=True, slots=True)
class Profile:
    """What a product can have. Channel numbers are those of the channel-status read."""

    relays: tuple[int, ...] = ()
    dimmers: tuple[int, ...] = ()
    reads_mode: bool = False  # the relays' use must be read first
    pairs: int = 0  # how many relay pairs can be set up as curtains, one bit each
    dali: bool = False  # newer firmware moves the relays behind 64 DALI lamps
    thermostat: bool = False
    floor_zones: int = 0
    motor: bool = False
    position: bool = False
    fans: tuple[int, ...] = ()


def _channels(count: int, first: int = 1) -> tuple[int, ...]:
    return tuple(range(first, first + count))


def _build() -> dict[int, Profile]:
    parts: dict[int, dict] = {}

    def add(codes: Iterable[int], **values: object) -> None:
        for code in codes:
            parts.setdefault(code, {}).update(values)

    # Panels, couplers and thermostats with relays, by number of relays.
    relay_panels = {
        1: (0x8153,),
        2: (0x8017, 0x8024, 0x8032, 0x8041, 0x804B, 0x804C, 0x807E, 0x808B, 0x8152),
        3: (
            0x1770, 0x177A, 0x1784, 0x1B80, 0x1B8A, 0x1B94, 0x1B9E, 0x2332, 0x2396, 0x23FA, 0x8013, 0x8014,
            0x8018, 0x801B, 0x801C, 0x801F, 0x8025, 0x8027, 0x802C, 0x803B, 0x804D, 0x804F, 0x8053, 0x806B,
            0x806C, 0x807F, 0x8081, 0x8085, 0x808C, 0x808F, 0x8093, 0x8095, 0x8096, 0x80D1, 0x80D2, 0x8121,
            0x812A, 0x8132, 0x8133, 0x8144, 0x814B, 0x814C, 0x814F, 0x8154,
        ),
        4: (0x8019, 0x8026, 0x8028, 0x8043, 0x8045, 0x8080, 0x8082, 0x8086, 0x808D, 0x812B, 0x8142, 0x8143),
        5: (0x8029, 0x8044, 0x8083, 0x8087, 0x812C),
        6: (0x801A, 0x80D0, 0x814A),
        9: (0x8150,),
    }
    for count, codes in relay_panels.items():
        add(codes, relays=_channels(count), reads_mode=True)
    add((0x801C, 0x80D2, 0x814B), dimmers=(4, 5))
    add((0x8154,), dimmers=(4, 5, 6, 7))
    add((0x80D1, 0x814C), dali=True)
    # Single-purpose outputs with nothing to set up.
    add((0x8051,), relays=(1,))
    add((0x801E, 0x802E, 0x8040, 0x8052), dimmers=(1,))
    add((0x1BB2, 0x804E), dimmers=_channels(4))
    add((0x8120,), dimmers=_channels(8))
    # Relay modules: neighbouring relays can be set up as a curtain.
    relay_modules = {
        4: (0x01A8,), 6: (0x01AA, 0x1BBB), 8: (0x01AC, 0x1BBA), 12: (0x01B8,), 20: (0x802D,), 24: (0x802B,),
    }
    for count, codes in relay_modules.items():
        add(codes, relays=_channels(count), pairs=count // 2)
    add((0x814E,), relays=_channels(8, _DALI_RELAY_OFFSET + 1), dimmers=_DALI_LAMPS, pairs=4)
    # Thermostats and touch panels with an air conditioner of their own, then infrared AC controllers.
    add(
        (
            0x177A, 0x1B9E, 0x2332, 0x23FA, 0x8014, 0x801D, 0x8027, 0x8028, 0x8029, 0x802C, 0x8044, 0x8045,
            0x804D, 0x806C, 0x8081, 0x8082, 0x8083, 0x8085, 0x8086, 0x8087, 0x8096, 0x80A8, 0x8121, 0x812A,
            0x812B, 0x812C, 0x8136, 0x8140, 0x8144, 0x8148,
            0x8036, 0x8038, 0x803D, 0x803E, 0x803F, 0x80BA, 0x812D, 0x812F,
        ),
        thermostat=True,
    )
    add(
        (
            0x177A, 0x1B9E, 0x2332, 0x23FA, 0x8014, 0x802C, 0x806C, 0x8081, 0x8082, 0x8083, 0x8085, 0x8086,
            0x8087, 0x8096, 0x80A8, 0x8121, 0x812A, 0x812B, 0x812C, 0x8136, 0x8140, 0x8144, 0x8148,
        ),
        floor_zones=1,
    )
    add((0x801D,), floor_zones=6)
    add((0x802F,), floor_zones=4)
    add((0x8010, 0x8055, 0x807C, 0x8110), motor=True)
    add((0x807C, 0x8110), position=True)
    add((0x80B9,), fans=_channels(4))
    add((0x801B, 0x80D0, 0x80D1, 0x80D2, 0x814A, 0x814B, 0x814C), fans=(PANEL_FAN,))
    return {code: Profile(**values) for code, values in parts.items()}


PROFILES = _build()

# Catalogue names, where the library has none or only a working title.
MODELS = {
    0x0076: "TIS-4DI-IN", 0x0085: "TIS-PIR-CM", 0x04B1: "IP-COM-PORT-OLD", 0x1BB2: "TIS-DIM-4CH-1A",
    0x1BB6: "DIM-TE-4CH-1.5A", 0x1BBB: "RLY-6CH-0-10V", 0x2332: "LUNA-TFT-43", 0x2396: "LUNA-9GANGS",
    0x23FA: "LUNA-BEDSIDE", 0x245E: "LUNA-BELL-3S", 0x8013: "IO-8G", 0x8014: "IO-AC-4G", 0x8015: "VEN-6S-BUS",
    0x8017: "TIT-2G-BUS", 0x8018: "TIT-3G-BUS", 0x8019: "TIT-4G-BUS", 0x801A: "TRITRON-8G6R5Z",
    0x801B: "TRITRON-8G3R5Z1F", 0x801C: "TRITRON-8G3R5Z2D", 0x801D: "AC-6VAL-6T", 0x801E: "ADS-BUS-1D",
    0x801F: "TIS-MER-ROTATE", 0x8020: "TIS-MER-6G-PB", 0x8021: "TIS-MER-9G-PB", 0x8022: "TIS-HEALTH-CM",
    0x8024: "VEN-2S-BUS", 0x8025: "VEN-3S-BUS", 0x8026: "VEN-4S-BUS", 0x8027: "VEN-AC-3R-HC-BUS",
    0x8028: "VEN-AC-4R-HC-BUS", 0x8029: "VEN-AC-5R-LC-BUS", 0x802B: "RCU-24R20Z", 0x802C: "TIT-TFT-BUS",
    0x802F: "TIS-4T-IN", 0x8032: "ZIG-ACM-2R-2Z", 0x8033: "ZIG-VEN-OUT-HOTEL-HRF-8033",
    0x8036: "MINI-AIR-AUTO-IRE-T", 0x8037: "BUS-PIR-CM", 0x803D: "AIR-AUTO-IRE-T", 0x803E: "BUS-AUTO-IRE-T",
    0x8042: "AIR-PIR-CM", 0x8046: "AIR-1IRE-T", 0x8048: "AIR-2IRE", 0x8051: "AIR-SOCKET-S", 0x8054: "TIS-AIR-BUS",
    0x8055: "PRJ-LFT-15K-130", 0x8057: "TIS-WS-71", 0x8058: "IP-COM-PORT", 0x8061: "TIS-KNX-PORT",
    0x8062: "TIS-TRV-16CNV", 0x8064: "LUNA-IN-HOTEL-HRF", 0x8065: "LUNA-IN-HOTEL-3T3L-HRF",
    0x8066: "IO-IN-HOTEL-HRF", 0x8067: "LUNA-OUT-HOTEL-HRF", 0x8068: "LUNA-OUT-HOTEL", 0x8069: "IO-OUT-HOTEL-HRF",
    0x806A: "IO-OUT-HOTEL", 0x806B: "TIS-MER-8G-PB", 0x806C: "TIS-MER-AC4G-PB", 0x806D: "IO-IN-HOTEL-LRF",
    0x806E: "IO-OUT-HOTEL-LRF", 0x806F: "LUNA-IN-HOTEL-LRF", 0x8070: "LUNA-OUT-HOTEL-LRF",
    0x8071: "LUNA-IN-HOTEL-3T3L-LRF", 0x807A: "TIS-ZIG-PORT", 0x807B: "TIS-AUD-SRV-4X-160W",
    0x807C: "TIS-M7-CURTAIN", 0x807E: "VEN-2G-HC-BUS-B", 0x807F: "VEN-3G-HC-BUS-B", 0x8080: "VEN-4G-HC-BUS-B",
    0x8081: "VEN-AC-3R-1.5-OLED-BUS", 0x8082: "VEN-AC-4R-1.5-OLED-BUS", 0x8083: "VEN-AC-5R-1.5-OLED-BUS",
    0x8085: "VEN-AC-3R-1.5-OLED", 0x8086: "VEN-AC-4R-1.5-OLED", 0x8087: "VEN-AC-5R-1.5-OLED",
    0x8089: "TIS-17VRF-AC", 0x808A: "TIS-19VRF-AC", 0x808B: "VEN-2G-HC-AIR-A", 0x808C: "VEN-3G-HC-AIR-A",
    0x808D: "VEN-4G-HC-AIR-A", 0x808F: "TIS-BEDSIDE-12G", 0x8090: "TIS-BUS-CONVERTER", 0x8091: "TIS-4CH-AIN",
    0x8092: "TIS-OUTDOOR-BELL", 0x8093: "TIS-SOL-3G", 0x8094: "MER-IN-HOTEL-LRF", 0x8095: "TER-2G",
    0x8096: "TIS-SOL-TFT", 0x8098: "MER-OUT-HOTEL-LRF", 0x8099: "TIS-GTY-1AC", 0x809A: "IO-OUT-HOTEL-HRF-809A",
    0x809B: "IO-OUT-HOTEL-809B", 0x809C: "LUNA-OUT-HOTEL-HRF-809C", 0x809D: "LUNA-OUT-HOTEL-809D",
    0x809E: "IO-IN-HOTEL-HRF-809E", 0x80A1: "CLICK-1G-PANEL-BUS", 0x80A2: "CLICK-2G-PANEL-BUS",
    0x80A3: "CLICK-3G-PANEL-BUS", 0x80A4: "CLICK-4G-PANEL-BUS", 0x80A6: "CLICK-6G-PANEL-BUS", 0x80A7: "TIS-SEC-PRO",
    0x80A8: "TIS-CLICK-AC-BUS", 0x80A9: "TIS-22DI-DIN", 0x80AA: "MER-IN-HOTEL-HRF-80AA", 0x80AB: "TIS-4AI-010V",
    0x80AC: "TIS-4AI-4-20MA", 0x80AD: "MER-OUT-HOTEL-HRF-80AD", 0x80B0: "TIS-OS-MMV2-IC", 0x80B4: "TIS-ERO-4G",
    0x80B6: "TIS-ERO-6G", 0x80B8: "TIS-C-BUS-CONVERTER", 0x80B9: "TIS-FAN-4CH", 0x80BA: "TIS-OS-MMV2-IRE",
    0x80C2: "TIS-SIR-2G", 0x80C3: "TIS-SIR-3G", 0x80C4: "TIS-SIR-4G", 0x80C6: "TIS-SIR-6G", 0x80C8: "TIS-SIR-8G",
    0x80D0: "TRITRON-10G6R5Z1F", 0x80D1: "TRITRON-10G3R5Z1F1DA", 0x80D2: "TRITRON-10G3R5Z2D1F",
    0x8110: "TIS-TM-120", 0x8120: "DIM-TE-8CH-1A", 0x8121: "TIS-MER-AC-TFT-2G", 0x8126: "TIS-NEO-PANEL-2G",
    0x8128: "TIS-NEO-PANEL-4G", 0x8129: "TIS-NEO-PANEL-8G", 0x812A: "ZIG-VEN-AC-3R-HC", 0x812B: "ZIG-VEN-AC-4R-HC",
    0x812C: "ZIG-VEN-AC-5R-LC", 0x812D: "MINI-ZIG-AUTO-IRE-T", 0x812F: "TIS-ZIG-OS-MMV2-IRE",
    0x8132: "EON-3G-SW-BEE", 0x8133: "EON-3G-IR-BEE-RD", 0x8134: "TIS-ZIG-HEALTH-CM",
    0x8136: "TIS-ZIG-BUS-CONVERTER", 0x8137: "TIS-ZIG-VALVE", 0x8139: "TIS-ZIG-ACM-6Z-IN",
    0x8140: "TIS-MER-AC-TFT-BUS", 0x8141: "TIS-MER-8G-BUS", 0x8142: "EON-4G-SW-BEE", 0x8143: "EON-4G-IR-BEE-RD",
    0x8144: "TIS-ZIG-EON-PANEL", 0x8145: "TIS-AIR-PURIFIER", 0x8147: "TIS-AIR-DEHUMIDIFIER",
    0x8148: "TIS-MER-AC-TFT-2G-BUS", 0x8149: "TIS-SMELL-CM", 0x814A: "TRITRON-ACM-6R9Z1F",
    0x814B: "TRITRON-ACM-3R9Z2D1F", 0x814C: "TRITRON-ACM-3R9Z1F1DA", 0x814E: "RCU-8R20Z-IP-DALI64",
    0x814F: "EON-3G-IR-BUS-RD", 0x8150: "TRITRON-10G9R5Z", 0x8152: "EON-2G-IR-BUS-RD", 0x8153: "EON-1G-IR-BUS-RD",
    0x8154: "TRITRON-10G3R5Z4D",
}


def model_of(dtype: DeviceType) -> str:
    """The name in the TIS catalogue, or the bare type code when there is only a working title."""
    if (name := MODELS.get(dtype.code)) is not None:
        return name
    return dtype.model if dtype.model.isascii() else f"TIS module {dtype.code:#06x}"


def profile_of(dtype: DeviceType) -> Profile:
    """The product's profile; a dimmer or relay module not listed here has the channels it reports."""
    if (known := PROFILES.get(dtype.code)) is not None:
        return known
    if dtype.category is Category.DIMMER:
        return Profile(dimmers=_channels(255))
    if dtype.category is Category.RELAY:
        return Profile(relays=_channels(255))
    return Profile()


def controllable(dtype: DeviceType) -> bool:
    """Whether the product can have anything Home Assistant controls."""
    return dtype.category is Category.HVAC or profile_of(dtype) != Profile()


@dataclass(slots=True)
class Answers:
    """What one module said about itself. None: it did not answer."""

    levels: list[int] | None = None
    mode: int | None = None
    paired: frozenset[int] = frozenset()  # pairs set up as curtains, counted from 0
    thermostat: bool = False
    floor: dict[int, tuple[int, int]] = field(default_factory=dict)  # zone -> lowest and highest setpoint


@dataclass(frozen=True, slots=True)
class Outputs:
    """The outputs to offer: free relays, dimmers, and curtains as (opening relay, closing relay)."""

    relays: tuple[int, ...] = ()
    dimmers: tuple[int, ...] = ()
    curtains: tuple[tuple[int, int], ...] = ()


def fans(dtype: DeviceType, answers: Answers) -> tuple[int, ...]:
    """The fan outputs of a module that answered."""
    if answers.levels is None:
        return ()
    return tuple(ch for ch in profile_of(dtype).fans if ch == PANEL_FAN or ch <= len(answers.levels))


def outputs(dtype: DeviceType, answers: Answers) -> Outputs:
    """The outputs in use, from the product's profile and what the module answered."""
    profile = profile_of(dtype)
    relays, dimmers = profile.relays, profile.dimmers
    if answers.levels is None:
        # The plain modules the library knows by their channel count are offered even when this read was
        # lost, as they always were. Anything else has to answer.
        if dtype.category not in (Category.DIMMER, Category.RELAY) or profile.reads_mode or not dtype.channels:
            return Outputs()
        count = dtype.channels
    else:
        count = len(answers.levels)
        if profile.dali and count > _DALI_RELAY_OFFSET:
            relays = tuple(ch + _DALI_RELAY_OFFSET for ch in relays)
            dimmers = _DALI_LAMPS
        # A level above 100 % marks a channel with nothing on it.
        dimmers = tuple(ch for ch in dimmers if ch <= count and answers.levels[ch - 1] <= 100)
    relays = tuple(ch for ch in relays if ch <= count)
    dimmers = tuple(ch for ch in dimmers if ch <= count)

    paired = answers.paired
    if profile.reads_mode:
        curtains = CURTAINS_IN_MODE.get(answers.mode) if answers.mode is not None else None
        if curtains is None or curtains * 2 > len(relays):
            return Outputs(dimmers=dimmers)  # they belong to an air conditioner, or their use is not known
        paired = frozenset(range(curtains))
    pairs = [relays[2 * n : 2 * n + 2] for n in sorted(paired)]
    whole = [pair for pair in pairs if len(pair) == 2]
    taken = {ch for pair in whole for ch in pair}
    return Outputs(
        relays=tuple(ch for ch in relays if ch not in taken),
        dimmers=dimmers,
        # The first relay of a pair closes the curtain, the second opens it.
        curtains=tuple((opening, closing) for closing, opening in whole),
    )


def decode_pairs(content: bytes, profile: Profile) -> frozenset[int]:
    """[one bit per pair, then each pair's run time]. The room control units have a two-byte mask."""
    size = 2 if profile.pairs > 6 or profile.dimmers else 1
    if len(content) < size:
        return frozenset()
    mask = int.from_bytes(content[:size], "big")
    return frozenset(n for n in range(profile.pairs) if mask >> n & 1)


async def _ask(gateway: TISGateway, address: tuple[int, int], opcode: int, content: bytes, reply: int) -> bytes | None:
    for _ in range(READ_ATTEMPTS):
        if (answer := await gateway.request(opcode, *address, content, reply, 1.0)) is not None:
            return answer.content
    return None


async def _async_ask_module(gateway: TISGateway, module: DiscoveredDevice) -> Answers:
    profile, address = profile_of(module.device_type), module.address
    answers = Answers()
    if profile.relays or profile.dimmers or profile.position or profile.fans:
        answers.levels = await gateway.read_channels(*address)
        if answers.levels is None:
            answers.levels = await gateway.read_channels(*address)
    if answers.levels and profile.reads_mode:
        mode = await _ask(gateway, address, OUTPUT_MODE, b"", OUTPUT_MODE_REPLY)
        answers.mode = mode[0] if mode else None
    if answers.levels and profile.pairs:
        pairs = await _ask(gateway, address, PAIRS, b"", PAIRS_REPLY)
        answers.paired = decode_pairs(pairs, profile) if pairs else frozenset()
    if profile.thermostat:
        status = await _ask(gateway, address, hvac.STATUS, b"", hvac.STATUS_REPLY)
        answers.thermostat = status is not None and hvac.decode_status(hvac.STATUS_REPLY, status) is not None
    for zone in range(profile.floor_zones):
        limits = await _ask(gateway, address, FLOOR_LIMITS, bytes([zone]) if zone else b"", FLOOR_LIMITS_REPLY)
        if limits is None:
            break
        if zone:
            limits = limits[1:] if limits[0] == zone else b""
        if len(limits) >= 3 and limits[0] == 0xF8 and limits[1] < limits[2]:
            answers.floor[zone] = (limits[1], limits[2])
    return answers


async def async_ask(gateway: TISGateway, modules: Iterable[DiscoveredDevice]) -> dict[tuple[int, int], Answers]:
    """Ask every controllable module what it has. Only reads; nothing is switched."""
    # A few at a time, like the hub: the bus answers one read after another, so asking every module at once
    # would leave the last replies of a big site outside the read timeout.
    slots = asyncio.Semaphore(MAX_PARALLEL_READS)
    asked = [m for m in modules if controllable(m.device_type)]

    async def ask(module: DiscoveredDevice) -> Answers:
        async with slots:
            return await _async_ask_module(gateway, module)

    return dict(zip((m.address for m in asked), await asyncio.gather(*(ask(m) for m in asked)), strict=True))
