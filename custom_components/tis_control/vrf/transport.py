"""How the integration reaches TIS-VRF-AC gateways: the part a TIS-bus transport would replace.

The hub (hub.py) only talks to a VrfTransport. Today there is one, Modbus RTU (modbus.py), over a serial
RS485 port or an RS485-to-Ethernet converter. A transport over the TIS bus (opcodes 0x201E/0x201F reads,
0xE3DB change notices) can be added later by implementing the same four calls; nothing above this layer
needs to change.

A "gateway" here is one TIS-VRF-AC, named by the transport's own id for it (the Modbus slave id).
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
