"""VRF indoor units behind a TIS-VRF-AC gateway, independent of how the gateway is reached.

The gateway keeps, for every indoor unit it can see, six status words and accepts four control words; it
also keeps five capability words for the air conditioning system it is connected to. This module only
knows what those words mean. How they are read and written (Modbus RTU today, maybe the TIS bus later)
is the transport's business, see transport.py.

Unit addresses are AA-BB as printed on the gateway's web page: AA is the refrigerant system (outdoor
unit) address, BB the indoor unit's address inside that system, 0..31.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum, IntFlag

UNITS_PER_SYSTEM = 32
STATUS_WORDS = 6
CONTROL_WORDS = 4
CONTROL_BASE = 4000
CAPABILITY_BASE = 8000
CAPABILITY_WORDS = 5
# Status words run from 0 and control words from 4000, so the status table cannot pass address 3999:
# (AA*32 + 31)*6 + 5 <= 3999 gives AA <= 20.
MAX_SYSTEM = 20


@dataclass(frozen=True, order=True, slots=True)
class UnitAddress:
    """AA-BB: refrigerant system (outdoor unit) and indoor unit inside it."""

    system: int
    index: int

    def __post_init__(self) -> None:
        if not 0 <= self.system <= MAX_SYSTEM or not 0 <= self.index < UNITS_PER_SYSTEM:
            raise ValueError(f"no such VRF unit address {self.system}-{self.index}")

    @property
    def number(self) -> int:
        """Position in the gateway's tables: AA*32 + BB."""
        return self.system * UNITS_PER_SYSTEM + self.index

    @classmethod
    def from_number(cls, number: int) -> UnitAddress:
        return cls(*divmod(number, UNITS_PER_SYSTEM))

    @property
    def status_register(self) -> int:
        return self.number * STATUS_WORDS

    @property
    def control_register(self) -> int:
        return CONTROL_BASE + self.number * CONTROL_WORDS

    def __str__(self) -> str:
        return f"{self.system}-{self.index}"

    @classmethod
    def parse(cls, text: str) -> UnitAddress:
        system, _, index = text.strip().partition("-")
        return cls(int(system), int(index))


class Mode(IntEnum):
    """Operating mode as the status and control words carry it (one bit each)."""

    COOL = 0x01
    DRY = 0x02
    FAN = 0x04
    HEAT = 0x08


class FanSpeed(IntEnum):
    """Fan speed in the low byte of the louvre/fan word."""

    AUTO = 0x00
    HIGH = 0x01
    MEDIUM = 0x02
    LOW = 0x04


class Power(IntEnum):
    """Values the power control word takes (the status word reads 1 on, 0 off)."""

    ON = 0x01
    OFF = 0x02


class SupportedModes(IntFlag):
    """Capability word 8001. Note the bit order differs from Mode: heat is bit 1 here, dry is bit 4.

    Bits 3 (warm up), 5 (automatic) and 6-11 (cooling, dry, sleep, sterilisation, fast dry) are listed in
    the PDF but have no control value in it, so they are kept for diagnostics only.
    """

    COOL = 1 << 0
    HEAT = 1 << 1
    FAN = 1 << 2
    WARM_UP = 1 << 3
    DRY = 1 << 4
    AUTO = 1 << 5


class SupportedFans(IntFlag):
    """Capability word 8002. Bits 3 and 4 (medium-high, medium-low) have no control value in the PDF."""

    HIGH = 1 << 0
    MEDIUM = 1 << 1
    LOW = 1 << 2
    MEDIUM_HIGH = 1 << 3
    MEDIUM_LOW = 1 << 4
    AUTO = 1 << 5


class SpecialFeatures(IntFlag):
    """Capability word 8004."""

    MASTER_SLAVE = 1 << 0
    SWING_UP_DOWN = 1 << 2
    SWING_LEFT_RIGHT = 1 << 3


MODE_FROM_CAPABILITY = {
    SupportedModes.COOL: Mode.COOL,
    SupportedModes.HEAT: Mode.HEAT,
    SupportedModes.FAN: Mode.FAN,
    SupportedModes.DRY: Mode.DRY,
}
FAN_FROM_CAPABILITY = {
    SupportedFans.AUTO: FanSpeed.AUTO,
    SupportedFans.LOW: FanSpeed.LOW,
    SupportedFans.MEDIUM: FanSpeed.MEDIUM,
    SupportedFans.HIGH: FanSpeed.HIGH,
}

BRANDS = {
    0x00: "VRF", 0x01: "Hitachi", 0x02: "Daikin", 0x03: "Toshiba", 0x04: "Mitsubishi Heavy Industries",
    0x05: "Mitsubishi Electric", 0x06: "Gree", 0x07: "Hisense", 0x08: "Midea", 0x09: "Haier", 0x0A: "LG",
    0x0D: "Samsung", 0x0E: "AUX", 0x0F: "Panasonic", 0x10: "York", 0x13: "Gree (4th generation)",
    0x15: "McQuay", 0x18: "TCL", 0x19: "Chigo", 0x1A: "Tianjia", 0x23: "York water machine",
    0x24: "Cool Wind", 0x25: "Qingdao York", 0x26: "Fujitsu", 0x65: "Emerson water machine",
    0x66: "McQuay water machine", 0xFF: "Simulator",
}

DEFAULT_MIN_TEMP = 16
DEFAULT_MAX_TEMP = 30


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What the connected air conditioning system can do (one set per gateway, words 8000-8004)."""

    brand: int
    modes: SupportedModes
    fans: SupportedFans
    max_temp: int
    min_temp: int
    special: SpecialFeatures

    @classmethod
    def decode(cls, words: list[int]) -> Capabilities:
        if len(words) != CAPABILITY_WORDS:
            raise ValueError(f"capabilities need {CAPABILITY_WORDS} words, got {len(words)}")
        max_temp, min_temp = words[3] >> 8, words[3] & 0xFF
        if not 0 < min_temp < max_temp:
            max_temp, min_temp = DEFAULT_MAX_TEMP, DEFAULT_MIN_TEMP
        return cls(
            brand=words[0] & 0xFF,
            modes=SupportedModes(words[1] & 0xFFFF),
            fans=SupportedFans(words[2] & 0xFF),
            max_temp=max_temp,
            min_temp=min_temp,
            special=SpecialFeatures(words[4] & 0xFF),
        )

    def encode(self) -> list[int]:
        return [self.brand, int(self.modes), int(self.fans), self.max_temp << 8 | self.min_temp, int(self.special)]

    @property
    def brand_name(self) -> str:
        return BRANDS.get(self.brand, f"brand 0x{self.brand:02X}")

    @property
    def controllable_modes(self) -> list[Mode]:
        """Modes the gateway both reports as supported and has a control value for."""
        return [mode for flag, mode in MODE_FROM_CAPABILITY.items() if flag in self.modes]

    @property
    def controllable_fans(self) -> list[FanSpeed]:
        return [fan for flag, fan in FAN_FROM_CAPABILITY.items() if flag in self.fans]

    @property
    def swing_up_down(self) -> bool:
        return SpecialFeatures.SWING_UP_DOWN in self.special

    @property
    def swing_left_right(self) -> bool:
        return SpecialFeatures.SWING_LEFT_RIGHT in self.special

    def as_dict(self) -> dict[str, int]:
        return dict(zip(("brand", "modes", "fans", "temps", "special"), self.encode(), strict=True))

    @classmethod
    def from_dict(cls, data: dict[str, int]) -> Capabilities:
        return cls.decode([data["brand"], data["modes"], data["fans"], data["temps"], data["special"]])


@dataclass(frozen=True, slots=True)
class Louvre:
    """The high byte of the louvre/fan word: front-rear (up-down) position in the high nibble and
    left-right position in the low nibble; 0 means that vane swings, 1..6 a fixed position.

    The PDF gives 0x00 swing, 0x01..0x06 left-right positions, 0x10..0x60 front-rear positions and 0x42 as
    "front-rear 4 and left-right 2"; reading each nibble on its own is our interpretation of those examples.
    """

    up_down: int = 0
    left_right: int = 0

    @classmethod
    def decode(cls, byte: int) -> Louvre:
        return cls(byte >> 4 & 0x0F, byte & 0x0F)

    def encode(self) -> int:
        return (self.up_down & 0x0F) << 4 | (self.left_right & 0x0F)


LOUVRE_POSITIONS = 6


@dataclass(frozen=True, slots=True)
class UnitStatus:
    """The six status words of one indoor unit, decoded."""

    power: bool
    fault: bool
    setpoint: int
    mode: int
    louvre: Louvre
    fan: int
    master: bool
    room_temp: int
    fault_code: int
    raw: tuple[int, ...] = field(default=(), compare=False)

    @classmethod
    def decode(cls, words: list[int] | tuple[int, ...]) -> UnitStatus:
        if len(words) != STATUS_WORDS:
            raise ValueError(f"a unit status is {STATUS_WORDS} words, got {len(words)}")
        w0, w1, w2, w3, w4, w5 = words
        return cls(
            power=bool(w0 & 0x01),
            fault=bool(w0 & 0x02),
            setpoint=w1 & 0xFF,
            mode=w2 & 0xFF,
            louvre=Louvre.decode(w3 >> 8 & 0xFF),
            fan=w3 & 0xFF,
            master=bool(w4 & 0x0100),
            room_temp=w4 & 0xFF,
            fault_code=w5,
            raw=tuple(words),
        )

    def encode(self) -> list[int]:
        return [
            int(self.power) | int(self.fault) << 1,
            self.setpoint,
            self.mode,
            self.louvre.encode() << 8 | self.fan,
            int(self.master) << 8 | (self.room_temp & 0xFF),
            self.fault_code,
        ]

    @property
    def known_mode(self) -> Mode | None:
        """The mode, or None for values the PDF does not define one control value for (0x03, 0x05...)."""
        try:
            return Mode(self.mode)
        except ValueError:
            return None

    @property
    def known_fan(self) -> FanSpeed | None:
        try:
            return FanSpeed(self.fan)
        except ValueError:
            return None

    @property
    def has_fault(self) -> bool:
        return self.fault or self.fault_code != 0

    @property
    def present(self) -> bool:
        """Whether a unit seems to be connected at this address.

        The PDF does not say what the gateway reports for an address with no unit. We assume all six words
        read zero there; a connected unit always has a setpoint (16-30 degC) or a room temperature. This
        must be checked on a real gateway.
        """
        return self.setpoint != 0 or self.room_temp != 0


@dataclass(slots=True)
class UnitCommand:
    """Words to write to one unit's control registers; None leaves that word alone."""

    power: Power | None = None
    setpoint: int | None = None
    mode: Mode | None = None
    louvre_fan: int | None = None

    def words(self) -> dict[int, int]:
        """Return {offset from the unit's control register: value} for every word to write."""
        values = (self.power, self.setpoint, self.mode, self.louvre_fan)
        return {offset: int(value) for offset, value in enumerate(values) if value is not None}


def louvre_fan_word(louvre: Louvre, fan: FanSpeed | int) -> int:
    """Both live in one control word, so changing one writes the other's current value back."""
    return louvre.encode() << 8 | int(fan)
