"""Fault reporting of one VRF indoor unit: a problem flag and the brand's fault code."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory

from .entity import VrfEntity
from .hub import UnitKey, VrfHub


class VrfFaultBinarySensor(VrfEntity, BinarySensorEntity):
    """On when the unit reports a fault (status bit) or a non-zero fault code."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "vrf_fault"

    def __init__(self, hub: VrfHub, entry_id: str, key: UnitKey) -> None:
        super().__init__(hub, entry_id, key)
        self._attr_unique_id = f"{self._unit_id}_fault"

    @property
    def is_on(self) -> bool | None:
        status = self.unit_status
        return None if status is None else status.has_fault


class VrfFaultCodeSensor(VrfEntity, SensorEntity):
    """The fault code as the gateway reports it; its meaning depends on the VRF brand (0 = no fault)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "vrf_fault_code"

    def __init__(self, hub: VrfHub, entry_id: str, key: UnitKey) -> None:
        super().__init__(hub, entry_id, key)
        self._attr_unique_id = f"{self._unit_id}_fault_code"

    @property
    def native_value(self) -> int | None:
        status = self.unit_status
        return None if status is None else status.fault_code
