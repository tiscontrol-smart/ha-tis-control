"""The TIS Control integration: TIS SmartBus lighting, curtains, AC, scenes and sensors, and VRF units, locally."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from tis_smartbus import TISConnectionError, TISGateway

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, issue_registry as ir

from . import bus
from .const import (
    CONF_CAPABILITIES,
    CONF_CONNECTION,
    CONF_DEVICES,
    CONF_GATEWAYS,
    CONF_KIND,
    CONF_UNITS,
    DOMAIN,
    KIND_VRF,
)
from .hub import TISHub, stand_alone_issue
from .vrf.entity import gateway_identifier
from .vrf.hub import GatewayConfig, VrfHub
from .vrf.modbus import transport_from_config
from .vrf.model import Capabilities, UnitAddress
from .vrf.tisbus import CONNECTION_TIS_BUS, TisBusVrfTransport
from .vrf.transport import VrfError, VrfTransport

PLATFORMS = [
    Platform.ALARM_CONTROL_PANEL,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.COVER,
    Platform.FAN,
    Platform.HUMIDIFIER,
    Platform.LIGHT,
    Platform.MEDIA_PLAYER,
    Platform.SENSOR,
    Platform.SWITCH,
]
VRF_PLATFORMS = [Platform.BINARY_SENSOR, Platform.CLIMATE, Platform.SENSOR]

# Lighting, curtain and scene platforms only ever see a TIS bus entry; climate, sensors and diagnostics
# see either kind.
type TISConfigEntry = ConfigEntry[TISHub]
type TISAnyConfigEntry = ConfigEntry[TISHub | VrfHub]


def is_vrf(entry: ConfigEntry) -> bool:
    return entry.data.get(CONF_KIND) == KIND_VRF


async def async_setup_entry(hass: HomeAssistant, entry: TISAnyConfigEntry) -> bool:
    if is_vrf(entry):
        return await _async_setup_vrf(hass, entry)
    return await _async_setup_bus(hass, cast(TISConfigEntry, entry))


async def _async_setup_bus(hass: HomeAssistant, entry: TISConfigEntry) -> bool:
    try:
        gateway = await bus.async_acquire(hass, entry.data[CONF_HOST], entry.data[CONF_PORT], TISGateway)
    except TISConnectionError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"host": entry.data[CONF_HOST]},
        ) from err
    hub = TISHub(hass, entry, gateway, entry.data[CONF_DEVICES])
    # Registered before anything else can fail, so a failed or cancelled setup closes the connection the
    # same way an unload does.
    entry.async_on_unload(hub.async_stop)
    try:
        await hub.async_start()
    except TISConnectionError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"host": entry.data[CONF_HOST]},
        ) from err
    entry.runtime_data = hub
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def vrf_transport(hass: HomeAssistant, data: Mapping[str, Any]) -> VrfTransport:
    """The transport for a VRF line: the TIS bus (sharing this machine's TIS bus connection) or Modbus."""
    if data.get(CONF_CONNECTION) != CONNECTION_TIS_BUS:
        return transport_from_config(data)
    host, port = data[CONF_HOST], data[CONF_PORT]

    async def acquire() -> TISGateway:
        return await bus.async_acquire(hass, host, port, TISGateway)

    async def release(gateway: TISGateway) -> None:
        await bus.async_release(hass, gateway)

    return TisBusVrfTransport(host, port, acquire, release)


async def _async_setup_vrf(hass: HomeAssistant, entry: TISAnyConfigEntry) -> bool:
    transport = vrf_transport(hass, entry.data)
    gateways = [
        GatewayConfig(
            gateway=g["slave"],
            units=[UnitAddress.parse(u) for u in g[CONF_UNITS]],
            capabilities=Capabilities.from_dict(g[CONF_CAPABILITIES]) if g.get(CONF_CAPABILITIES) else None,
        )
        for g in entry.data[CONF_GATEWAYS]
    ]
    hub = VrfHub(hass, entry, transport, gateways)
    entry.async_on_unload(hub.async_stop)
    try:
        await hub.async_start()
    except VrfError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="vrf_cannot_connect",
            translation_placeholders={"line": transport.name},
        ) from err
    registry = dr.async_get(hass)
    for gateway in gateways:
        caps = hub.capabilities.get(gateway.gateway)
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={gateway_identifier(entry.entry_id, gateway.gateway)},
            name=f"TIS-VRF-AC gateway {transport.gateway_label(gateway.gateway)}",
            manufacturer="TIS Control",
            model=f"TIS-VRF-AC ({caps.brand_name})" if caps else "TIS-VRF-AC",
        )
        hub.gateway_devices[gateway.gateway] = device.id
    entry.runtime_data = hub
    await hass.config_entries.async_forward_entry_setups(entry, VRF_PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TISAnyConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, VRF_PLATFORMS if is_vrf(entry) else PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: TISAnyConfigEntry) -> None:
    """Take this entry's messages out of Repairs."""
    for device in entry.data.get(CONF_DEVICES, ()):
        ir.async_delete_issue(hass, DOMAIN, stand_alone_issue(entry.entry_id, (device["subnet"], device["device"])))
