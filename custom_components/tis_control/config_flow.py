"""Config flow: a TIS bus gateway and its devices, or a line of TIS-VRF-AC gateways and their units."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from tis_smartbus import (
    DEFAULT_PORT,
    Category,
    DiscoveredDevice,
    TISConnectionError,
    TISGateway,
)
import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from . import bus_sensors
from .const import (
    CONF_BAUDRATE,
    CONF_CAPABILITIES,
    CONF_CONNECTION,
    CONF_DEVICES,
    CONF_GATEWAYS,
    CONF_KIND,
    CONF_MODULES,
    CONF_PARITY,
    CONF_SERIAL_PORT,
    CONF_SLAVES,
    CONF_STUDIO_JSON,
    CONF_SYSTEMS,
    CONF_UNITS,
    DISCOVERY_TIMEOUT,
    DOMAIN,
    KIND_VRF,
    MAX_PARALLEL_READS,
)
from .device_list import (
    InvalidDeviceList,
    from_discovery,
    from_studio_json,
    has_outputs,
)
from .vrf.discovery import FoundGateway, async_discover, parse_numbers
from .vrf.modbus import (
    CONNECTION_RTU_OVER_TCP,
    CONNECTION_SERIAL,
    CONNECTION_TCP,
    DEFAULT_BAUDRATE,
    DEFAULT_PARITY,
    PARITIES,
)
from . import vrf_transport
from .vrf.model import MAX_SYSTEM
from .vrf.tisbus import CONNECTION_TIS_BUS, parse_modules
from .vrf.transport import VrfConnectionError, VrfTransport

_LOGGER = logging.getLogger(__name__)

# On a busy bus one discovery pass now and then misses a whole module (measured on a real site: 3 passes
# in 6 missed one output module); any two passes together found them all.
DISCOVERY_PASSES = 2


async def _async_discover(gateway: TISGateway) -> list[DiscoveredDevice]:
    """Ask the bus DISCOVERY_PASSES times and merge what answered, keeping any module name heard.

    Sites sometimes have two devices on one address (measured: a 4-channel dimmer and a touch panel both
    at 1.60), and a pass records whichever answered first. A module Home Assistant can control wins over
    one it cannot, so a panel never hides a dimmer.
    """
    found: dict[tuple[int, int], DiscoveredDevice] = {}
    for _ in range(DISCOVERY_PASSES):
        for module in await gateway.discover(DISCOVERY_TIMEOUT):
            known = found.get(module.address)
            if known is None or (_controllable(module) and not _controllable(known)):
                if known is not None and not module.name:
                    module.name = known.name
                found[module.address] = module
            elif module.name and not known.name:
                known.name = module.name
    return sorted(found.values(), key=lambda m: m.address)


# Modbus slave ids a gateway can have, and the refrigerant systems searched by default.
SLAVE_RANGE = (1, 247)
DEFAULT_SYSTEMS = "0-7"
DEFAULT_MODBUS_PORT = 502


def _controllable(module: DiscoveredDevice) -> bool:
    return has_outputs(module) or module.device_type.category is Category.HVAC


class TISConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._host = ""
        self._port = DEFAULT_PORT
        self._found: list[DiscoveredDevice] = []
        self._channel_counts: dict[tuple[int, int], int] = {}
        self._sensors: list[dict[str, Any]] = []
        self._vrf: dict[str, Any] = {}
        self._vrf_found: list[FoundGateway] = []
        self._vrf_labels: VrfTransport | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose what to add: a TIS bus gateway, or a line of VRF gateways."""
        return self.async_show_menu(step_id="user", menu_options=["gateway", "vrf"])

    async def async_step_gateway(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The TIS IP gateway; the modules behind it are looked for on the bus."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._host = user_input[CONF_HOST].strip()
            self._port = user_input[CONF_PORT]
            # raise_on_progress=False: a setup someone walked away from must not block a new one.
            await self.async_set_unique_id(f"{self._host}:{self._port}", raise_on_progress=False)
            self._abort_if_unique_id_configured()
            gateway = TISGateway(self._host, self._port)
            try:
                await gateway.connect()
                self._found = await _async_discover(gateway)
                await self._count_channels(gateway)
                self._sensors = await bus_sensors.async_probe(gateway, self._found)
            except TISConnectionError:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected error talking to the TIS gateway")
                errors["base"] = "unknown"
            finally:
                await gateway.close()
            if not errors and not self._found:
                errors["base"] = "no_devices"
            if not errors:
                return await self.async_step_source()
        return self.async_show_form(
            step_id="gateway",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=self._host): str,
                    vol.Required(CONF_PORT, default=self._port): int,
                }
            ),
            errors=errors,
        )

    async def async_step_source(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="source",
            menu_options=["discovered", "studio"],
            description_placeholders={"count": str(len(self._found))},
        )

    async def async_step_discovered(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        devices = bus_sensors.merge(from_discovery(self._found, self._channel_counts), self._sensors)
        if not devices:
            return self.async_abort(reason="nothing_controllable")
        return self._create(devices)

    async def async_step_studio(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                devices = from_studio_json(user_input[CONF_STUDIO_JSON])
            except InvalidDeviceList as err:
                _LOGGER.debug("Studio export rejected: %s", err)
                errors["base"] = "invalid_studio_json"
            else:
                return self._create(bus_sensors.merge(devices, self._sensors))
        return self.async_show_form(
            step_id="studio",
            data_schema=vol.Schema(
                {vol.Required(CONF_STUDIO_JSON): TextSelector(TextSelectorConfig(multiline=True))}
            ),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Point an entry at a different gateway (new IP, etc.) and add sensors it does not have yet."""
        entry = self._get_reconfigure_entry()
        if entry.data.get(CONF_KIND) == KIND_VRF:
            return self.async_abort(reason="vrf_reconfigure")
        errors: dict[str, str] = {}
        if user_input is not None:
            host, port = user_input[CONF_HOST].strip(), user_input[CONF_PORT]
            unique_id = f"{host}:{port}"
            if unique_id != entry.unique_id:
                await self.async_set_unique_id(unique_id, raise_on_progress=False)
                self._abort_if_unique_id_configured()
            gateway = TISGateway(host, port)
            try:
                await gateway.connect()
                heard = await _async_discover(gateway)
                sensors = await bus_sensors.async_probe(gateway, heard)
            except TISConnectionError:
                errors["base"] = "cannot_connect"
            finally:
                await gateway.close()
            if not errors and not heard:
                errors["base"] = "no_devices"
            if not errors:
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=unique_id,
                    title=f"TIS gateway {host}",
                    data_updates={
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_DEVICES: bus_sensors.merge(entry.data[CONF_DEVICES], sensors),
                    },
                )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=entry.data[CONF_HOST]): str,
                    vol.Required(CONF_PORT, default=entry.data[CONF_PORT]): int,
                }
            ),
            errors=errors,
        )

    async def _count_channels(self, gateway: TISGateway) -> None:
        """Ask each output module how many channels it has (read-only)."""
        modules = [m for m in self._found if has_outputs(m)]
        # A few at a time, like the hub: the bus answers one read after another, so asking every
        # module at once would leave the last replies of a big site outside the read timeout.
        slots = asyncio.Semaphore(MAX_PARALLEL_READS)

        async def read(module: DiscoveredDevice) -> list[int] | None:
            async with slots:
                return await gateway.read_channels(module.subnet, module.device)

        replies = await asyncio.gather(*(read(m) for m in modules))
        self._channel_counts = {
            m.address: len(levels) for m, levels in zip(modules, replies, strict=True) if levels
        }

    def _site_already_configured(self, devices: list[dict[str, Any]]) -> bool:
        """Return True if an existing entry already has any of these modules."""
        found = {(d["subnet"], d["device"]) for d in devices}
        return any(
            found & {(d["subnet"], d["device"]) for d in entry.data.get(CONF_DEVICES, ())}
            for entry in self._async_current_entries(include_ignore=False)
        )

    def _create(self, devices: list[dict[str, Any]]) -> ConfigFlowResult:
        if self._site_already_configured(devices):
            # Every gateway of a site reaches the same modules: one entry covers them all.
            return self.async_abort(reason="already_configured")
        return self.async_create_entry(
            title=f"TIS gateway {self._host}",
            data={CONF_HOST: self._host, CONF_PORT: self._port, CONF_DEVICES: devices},
        )

    # ---- VRF: TIS-VRF-AC gateways on one Modbus line, or on the TIS bus ----

    async def async_step_vrf(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """How the VRF gateways' RS485 line reaches Home Assistant."""
        return self.async_show_menu(step_id="vrf", menu_options=["vrf_tis_bus", "vrf_serial", "vrf_network"])

    async def async_step_vrf_tis_bus(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The TIS-VRF-AC gateways' own TIS bus connection, through a TIS IP gateway (IP-COM-PORT)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            line = {
                CONF_CONNECTION: CONNECTION_TIS_BUS,
                CONF_HOST: user_input[CONF_HOST].strip(),
                CONF_PORT: user_input[CONF_PORT],
            }
            try:
                modules = parse_modules(user_input[CONF_MODULES])
            except ValueError:
                errors[CONF_MODULES] = "invalid_modules"
            else:
                unique_id = f"vrf:tis_bus:{','.join(str(m) for m in modules)}"
                result = await self._async_vrf_found(line, modules, [], unique_id, errors)
                if result is not None:
                    return result
        values = user_input or {}
        return self.async_show_form(
            step_id="vrf_tis_bus",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=values.get(CONF_HOST, "")): str,
                    vol.Required(CONF_PORT, default=values.get(CONF_PORT, DEFAULT_PORT)): int,
                    vol.Required(CONF_MODULES, default=values.get(CONF_MODULES, "")): str,
                }
            ),
            errors=errors,
            description_placeholders=self._vrf_placeholders(),
        )

    async def async_step_vrf_serial(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """An RS485 adapter plugged into this machine (USB-RS485)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            line = {
                CONF_CONNECTION: CONNECTION_SERIAL,
                CONF_SERIAL_PORT: user_input[CONF_SERIAL_PORT].strip(),
                CONF_BAUDRATE: user_input[CONF_BAUDRATE],
                CONF_PARITY: user_input[CONF_PARITY],
            }
            result = await self._async_vrf_search(line, user_input, f"vrf:{line[CONF_SERIAL_PORT]}", errors)
            if result is not None:
                return result
        values = user_input or {}
        return self.async_show_form(
            step_id="vrf_serial",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SERIAL_PORT, default=values.get(CONF_SERIAL_PORT, "/dev/ttyUSB0")): str,
                    vol.Required(CONF_BAUDRATE, default=values.get(CONF_BAUDRATE, DEFAULT_BAUDRATE)): int,
                    vol.Required(CONF_PARITY, default=values.get(CONF_PARITY, DEFAULT_PARITY)): SelectSelector(
                        SelectSelectorConfig(
                            options=list(PARITIES), mode=SelectSelectorMode.DROPDOWN, translation_key="vrf_parity"
                        )
                    ),
                    **self._vrf_search_fields(values),
                }
            ),
            errors=errors,
            description_placeholders=self._vrf_placeholders(),
        )

    async def async_step_vrf_network(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """An RS485-to-Ethernet converter on the network."""
        errors: dict[str, str] = {}
        if user_input is not None:
            line = {
                CONF_CONNECTION: user_input[CONF_CONNECTION],
                CONF_HOST: user_input[CONF_HOST].strip(),
                CONF_PORT: user_input[CONF_PORT],
            }
            unique_id = f"vrf:{line[CONF_HOST]}:{line[CONF_PORT]}"
            result = await self._async_vrf_search(line, user_input, unique_id, errors)
            if result is not None:
                return result
        values = user_input or {}
        return self.async_show_form(
            step_id="vrf_network",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=values.get(CONF_HOST, "")): str,
                    vol.Required(CONF_PORT, default=values.get(CONF_PORT, DEFAULT_MODBUS_PORT)): int,
                    vol.Required(
                        CONF_CONNECTION, default=values.get(CONF_CONNECTION, CONNECTION_RTU_OVER_TCP)
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[CONNECTION_RTU_OVER_TCP, CONNECTION_TCP],
                            mode=SelectSelectorMode.LIST,
                            translation_key="vrf_framing",
                        )
                    ),
                    **self._vrf_search_fields(values),
                }
            ),
            errors=errors,
            description_placeholders=self._vrf_placeholders(),
        )

    @staticmethod
    def _vrf_search_fields(values: dict[str, Any]) -> dict[Any, Any]:
        return {
            vol.Required(CONF_SLAVES, default=values.get(CONF_SLAVES, "1")): str,
            vol.Required(CONF_SYSTEMS, default=values.get(CONF_SYSTEMS, DEFAULT_SYSTEMS)): str,
        }

    def _vrf_placeholders(self) -> dict[str, str]:
        return {"silent": ", ".join(str(g) for g in self._vrf.get("silent", ())) or "-"}

    async def _async_vrf_search(
        self, line: dict[str, Any], user_input: dict[str, Any], unique_id: str, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Check the form, open the line and look for the gateways and their units."""
        try:
            slaves = parse_numbers(user_input[CONF_SLAVES], *SLAVE_RANGE)
        except ValueError:
            errors[CONF_SLAVES] = "invalid_slaves"
        try:
            systems = parse_numbers(user_input[CONF_SYSTEMS], 0, MAX_SYSTEM)
        except ValueError:
            errors[CONF_SYSTEMS] = "invalid_systems"
        if errors:
            return None
        return await self._async_vrf_found(line, slaves, systems, unique_id, errors)

    async def _async_vrf_found(
        self, line: dict[str, Any], gateways: list[int], systems: list[int], unique_id: str, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Open the line and look for the gateways and their units."""
        await self.async_set_unique_id(unique_id, raise_on_progress=False)
        self._abort_if_unique_id_configured()
        try:
            transport: VrfTransport = vrf_transport(self.hass, line)
        except ValueError:
            errors["base"] = "cannot_connect"
            return None
        self._vrf_labels = transport
        try:
            await transport.connect()
            found, silent = await async_discover(transport, gateways, systems)
        except VrfConnectionError:
            errors["base"] = "cannot_connect"
            return None
        except Exception:
            _LOGGER.exception("Unexpected error talking to the VRF gateways")
            errors["base"] = "unknown"
            return None
        finally:
            await transport.close()
        self._vrf = {**line, "silent": [transport.gateway_label(g) for g in silent]}
        if silent:
            errors["base"] = "vrf_gateway_silent"
            return None
        if not any(g.units for g in found):
            errors["base"] = "vrf_no_units"
            return None
        self._vrf_found = found
        return await self.async_step_vrf_confirm()

    async def async_step_vrf_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show what was found; create the entry on confirm."""
        transport = self._vrf_labels
        assert transport is not None  # set by the search that led here
        if user_input is not None:
            line = {k: v for k, v in self._vrf.items() if k != "silent"}
            where = line.get(CONF_SERIAL_PORT) or f"{line[CONF_HOST]}:{line[CONF_PORT]}"
            if line.get(CONF_CONNECTION) == CONNECTION_TIS_BUS:
                modules = ", ".join(transport.gateway_label(g.gateway) for g in self._vrf_found)
                where = f"{modules} via {line[CONF_HOST]}"
            return self.async_create_entry(
                title=f"TIS VRF {where}",
                data={
                    CONF_KIND: KIND_VRF,
                    **line,
                    CONF_GATEWAYS: [
                        {
                            "slave": g.gateway,
                            CONF_CAPABILITIES: g.capabilities.as_dict(),
                            CONF_UNITS: [str(u) for u in g.units],
                        }
                        for g in self._vrf_found
                    ],
                },
            )
        summary = "\n".join(
            f"- Gateway {transport.gateway_label(g.gateway)} ({g.capabilities.brand_name}): {len(g.units)} indoor units"
            + (f", {transport.unit_label(g.units[0])} to {transport.unit_label(g.units[-1])}" if g.units else "")
            for g in self._vrf_found
        )
        return self.async_show_form(
            step_id="vrf_confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "count": str(sum(len(g.units) for g in self._vrf_found)),
                "summary": summary,
            },
        )
