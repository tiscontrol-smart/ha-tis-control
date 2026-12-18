"""Find the gateways and indoor units present on a VRF line (used by the config flow)."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging

from .model import UNITS_PER_SYSTEM, Capabilities, UnitAddress
from .transport import VrfNoReply, VrfTransport

_LOGGER = logging.getLogger(__name__)


def parse_numbers(text: str, low: int, high: int) -> list[int]:
    """Parse "1, 2, 5-7" into [1, 2, 5, 6, 7]; every number must be in low..high. Raises ValueError."""
    numbers: set[int] = set()
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        first, dash, last = part.partition("-")
        start = int(first)
        end = int(last) if dash else start
        if not low <= start <= end <= high:
            raise ValueError(f"{part} is outside {low}-{high}")
        numbers.update(range(start, end + 1))
    if not numbers:
        raise ValueError("no numbers")
    return sorted(numbers)


@dataclass
class FoundGateway:
    gateway: int
    capabilities: Capabilities
    units: list[UnitAddress] = field(default_factory=list)


async def async_discover(
    transport: VrfTransport, gateways: list[int], systems: list[int]
) -> tuple[list[FoundGateway], list[int]]:
    """Ask each gateway for its capabilities and read its units: the ones it lists when the transport can
    ask for them (the TIS bus), otherwise every address in the given systems.

    Returns the gateways that answered with the units present behind each, and the gateways that did not
    answer at all.
    """
    found: list[FoundGateway] = []
    silent: list[int] = []
    addresses = [UnitAddress(system, index) for system in systems for index in range(UNITS_PER_SYSTEM)]
    for gateway in gateways:
        try:
            caps = await transport.read_capabilities(gateway)
        except VrfNoReply as err:
            _LOGGER.debug("VRF gateway %s did not answer: %s", gateway, err)
            silent.append(gateway)
            continue
        listed = await transport.list_units(gateway)
        statuses = await transport.read_units(gateway, addresses if listed is None else listed)
        units = [unit for unit, status in statuses.items() if status is not None and status.present]
        found.append(FoundGateway(gateway, caps, sorted(units)))
    return found, silent
