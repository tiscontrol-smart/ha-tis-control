"""Turn discovery results or a TIS Studio export into the stored device list.

Each entry is a plain dict (it is stored in the config entry)::

    {"id", "name", "type", "subnet", "device", "channel"?, "dimmable"?, "area"?, "scene"?,
     "module"?, "model"?}

``type`` is one of const.KINDS; ``module`` names the physical TIS module the entity sits on.
"""

from __future__ import annotations

import json
from typing import Any

from tis_smartbus import Category, DiscoveredDevice

from . import products
from .const import (
    KIND_BINARY_SENSOR,
    KIND_CLIMATE,
    KIND_COVER,
    KIND_FAN,
    KIND_LIGHT,
    KIND_SCENE,
    KIND_SENSOR,
    KIND_SWITCH,
    KINDS,
)


class InvalidDeviceList(ValueError):
    """The pasted Studio export could not be used."""


def from_discovery(
    found: list[DiscoveredDevice], answers: dict[tuple[int, int], products.Answers] | None = None
) -> list[dict[str, Any]]:
    """Entities for everything the modules can do, from their type and what they said about themselves."""
    answers = answers or {}
    out: list[dict[str, Any]] = []
    for mod in found:
        dtype = mod.device_type
        model = products.model_of(dtype)
        profile = products.profile_of(dtype)
        answer = answers.get(mod.address) or products.Answers()
        prefix = f"{mod.subnet}_{mod.device}"
        common = {
            "subnet": mod.subnet,
            "device": mod.device,
            "module": mod.name or f"{model} {mod.subnet}.{mod.device}",
            "model": model,
        }
        used = products.outputs(dtype, answer)
        for ch in sorted((*used.relays, *used.dimmers)):
            dimmable = ch in used.dimmers
            out.append({
                **common,
                "id": f"{prefix}_{ch}",
                "name": f"Channel {ch}",
                "type": KIND_LIGHT if dimmable else KIND_SWITCH,
                "channel": ch,
                "dimmable": dimmable,
            })
        for opening, closing in used.curtains:
            out.append({
                **common,
                "id": f"{prefix}_curtain_{closing}",
                "name": f"Curtain {closing}-{opening}" if closing < opening else f"Curtain {opening}-{closing}",
                "type": KIND_COVER,
                "open": opening,
                "close": closing,
            })
        fans = products.fans(dtype, answer)
        for ch in fans:
            out.append({
                **common,
                "id": f"{prefix}_fan_{ch}",
                "name": f"Fan {ch}" if len(fans) > 1 else "Fan",
                "type": KIND_FAN,
                "channel": ch,
            })
        if profile.motor:
            out.append({
                **common,
                "id": f"{prefix}_motor",
                "name": "Motor",
                "type": KIND_COVER,
                "channel": 1,
                "motor": True,
                "position": profile.position and bool(answer.levels),
            })
        if dtype.category is Category.HVAC:
            out.append({**common, "id": f"{prefix}_ac", "name": "Air conditioner", "type": KIND_CLIMATE})
        elif answer.thermostat:
            out.append({**common, "id": f"{prefix}_ac", "name": "Air conditioner", "type": KIND_CLIMATE,
                        "thermostat": True})
        for zone, (low, high) in answer.floor.items():
            out.append({
                **common,
                "id": f"{prefix}_floor_{zone}",
                "name": f"Floor heating {zone + 1}" if profile.floor_zones > 1 else "Floor heating",
                "type": KIND_CLIMATE,
                "read": f"floor_{zone}",
                "zone": zone,
                "minTemp": low,
                "maxTemp": high,
            })
    return out


def additions(devices: list[dict[str, Any]], found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What a newer version can control on modules an older one could not, for an existing device list.

    Modules that already have a control keep exactly what they have: their entities may be in use, and a list
    imported from TIS Studio leaves channels out on purpose.
    """
    sensors = (KIND_SENSOR, KIND_BINARY_SENSOR)
    controlled = {(d["subnet"], d["device"]) for d in devices if d["type"] not in sensors}
    return [d for d in found if (d["subnet"], d["device"]) not in controlled]


def _int(entry: dict[str, Any], key: str, lo: int, hi: int) -> int:
    try:
        value = int(entry[key])
    except (KeyError, TypeError, ValueError) as err:
        raise InvalidDeviceList(f"{entry.get('name') or entry.get('id')}: missing {key}") from err
    if not lo <= value <= hi:
        raise InvalidDeviceList(f"{entry.get('name') or entry.get('id')}: {key} out of range")
    return value


def from_studio_json(text: str) -> list[dict[str, Any]]:
    """Parse TIS Studio's Home Assistant export (the bridge's devices.json)."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as err:
        raise InvalidDeviceList("not valid JSON") from err
    items = data.get("devices") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        raise InvalidDeviceList("no devices in the export")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, dict) or raw.get("type") not in KINDS:
            continue
        entry: dict[str, Any] = {
            "id": str(raw.get("id") or "").strip(),
            "name": str(raw.get("name") or raw.get("id") or "").strip(),
            "type": raw["type"],
            "subnet": _int(raw, "subnet", 1, 254),
            "device": _int(raw, "device", 1, 254),
        }
        if raw.get("deviceName"):
            entry["module"] = str(raw["deviceName"])
        if entry["type"] == KIND_SCENE:
            entry["area"] = _int({**raw, "area": raw.get("area", 1)}, "area", 0, 255)
            entry["scene"] = _int({**raw, "scene": raw.get("scene", 1)}, "scene", 0, 255)
        elif entry["type"] != KIND_CLIMATE:
            entry["channel"] = _int(raw, "channel", 1, 255)
            entry["dimmable"] = bool(raw.get("dimmable"))
        if not entry["id"]:
            entry["id"] = f"{entry['subnet']}_{entry['device']}_{entry.get('channel', entry['type'])}"
        if entry["id"] in seen:
            continue
        seen.add(entry["id"])
        out.append(entry)
    if not out:
        raise InvalidDeviceList("no supported devices in the export")
    return out
