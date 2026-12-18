"""How the integration reaches TIS-VRF-AC gateways: the part a TIS-bus transport would replace.

The hub (hub.py) only talks to a VrfTransport. There are two: Modbus RTU (modbus.py), over a serial
RS485 port or an RS485-to-Ethernet converter, and the TIS bus (tisbus.py), through a TIS IP gateway.

A "gateway" here is one TIS-VRF-AC, named by the transport's own id for it (the Modbus slave id, or the
module's TIS bus address).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterable

from .model import Capabilities, UnitAddress, UnitCommand, UnitStatus


class VrfError(Exception):
    """Base error of a VRF transport."""


class VrfConnectionError(VrfError):
    """The line itself cannot be opened (serial port missing, converter unreachable)."""


class VrfNoReply(VrfError):
    """The gateway did not answer, or answered with an error."""


class VrfTransport(ABC):
    """Reads and writes the gateways on one line."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Human description of the line, for logs and diagnostics."""

    def gateway_label(self, gateway: int) -> str:
        """How people know this gateway (shown in device names)."""
        return str(gateway)

    def unit_label(self, unit: UnitAddress) -> str:
        """How people know this unit (shown in device names)."""
        return str(unit)

    async def list_units(self, gateway: int) -> list[UnitAddress] | None:
        """The units this gateway reports, when the transport can ask for them; None when it cannot (then
        discovery reads every address instead). Raises VrfNoReply."""
        return None

    @abstractmethod
    async def connect(self) -> None:
        """Open the line. Raises VrfConnectionError."""

    @abstractmethod
    async def close(self) -> None:
        """Close the line."""

    @abstractmethod
    async def read_capabilities(self, gateway: int) -> Capabilities:
        """Read what the system behind this gateway supports. Raises VrfNoReply."""

    @abstractmethod
    async def read_units(
        self, gateway: int, units: Iterable[UnitAddress]
    ) -> dict[UnitAddress, UnitStatus | None]:
        """Read the status of these units on one gateway, in as few requests as the transport can.

        Every unit asked for is in the result; None means its read got no answer this time. Raises
        VrfConnectionError only when the line itself is gone.
        """

    @abstractmethod
    async def write(self, gateway: int, unit: UnitAddress, command: UnitCommand) -> None:
        """Send a command to one unit. Raises VrfNoReply or VrfConnectionError."""
