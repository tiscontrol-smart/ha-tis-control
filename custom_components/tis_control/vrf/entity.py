"""Base entity for one VRF indoor unit."""

from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from ..const import DOMAIN
from .hub import UnitKey, VrfHub
from .model import Capabilities, UnitCommand, UnitStatus
from .transport import VrfError

# Home Assistant 2026.8 links a device to its parent by the parent's device id; older ones by identifier.
VIA_DEVICE_ID = "via_device_id" in DeviceInfo.__annotations__


def gateway_identifier(entry_id: str, gateway: int) -> tuple[str, str]:
    return (DOMAIN, f"{entry_id}_vrf_{gateway}")


class VrfEntity(Entity):
    """One indoor unit (AA-BB) behind one gateway."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: VrfHub, entry_id: str, key: UnitKey) -> None:
        self.hub = hub
        self.key = key
        gateway, unit = key
        self._unit_id = f"{entry_id}_vrf_{gateway}_{unit.system}_{unit.index}"
        caps = hub.capabilities.get(gateway)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._unit_id)},
            name=f"VRF unit {hub.transport.unit_label(unit)} (gateway {hub.transport.gateway_label(gateway)})",
            manufacturer=caps.brand_name if caps else None,
            model="VRF indoor unit",
        )
        if VIA_DEVICE_ID and gateway in hub.gateway_devices:
            self._attr_device_info["via_device_id"] = hub.gateway_devices[gateway]
        elif not VIA_DEVICE_ID:
            self._attr_device_info["via_device"] = gateway_identifier(entry_id, gateway)  # type: ignore[typeddict-unknown-key]

    @property
    def capabilities(self) -> Capabilities:
        return self.hub.capabilities[self.key[0]]

    @property
    def unit_status(self) -> UnitStatus | None:
        return self.hub.status.get(self.key)

    @property
    def available(self) -> bool:
        return self.hub.is_online(self.key)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.hub.subscribe(self.key, self.async_write_ha_state))

    async def _async_send(self, command: UnitCommand, **shown: object) -> None:
        try:
            await self.hub.async_command(self.key, command, **shown)
        except VrfError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="vrf_no_reply",
                translation_placeholders={
                    "unit": self.hub.transport.unit_label(self.key[1]),
                    "gateway": self.hub.transport.gateway_label(self.key[0]),
                },
            ) from err
