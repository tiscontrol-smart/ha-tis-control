"""Constants for TIS Control."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "tis_control"

CONF_DEVICES = "devices"
CONF_STUDIO_JSON = "studio_json"

# Modules that announce their changes are updated instantly; the poll only heals missed broadcasts.
POLL_INTERVAL = timedelta(seconds=30)

# How many status reads may wait for a reply at once. The bus runs at 9600 baud: a read and its reply take
# about 70 ms including the gap the gateway leaves between frames, so firing every module at once would
# leave the last replies of a 30-module site outside the read timeout. Four at a time keeps each read's
# wait near 0.3 s and still reads 60 modules in about 4 s, well inside POLL_INTERVAL.
MAX_PARALLEL_READS = 4
# Long enough to also catch modules that only show up through their own periodic broadcasts.
DISCOVERY_TIMEOUT = 8.0

# Entity kinds in a device list (same names as TIS Studio's Home Assistant export).
KIND_LIGHT = "light"
KIND_SWITCH = "switch"
KIND_COVER = "cover"
KIND_CLIMATE = "climate"
KIND_SCENE = "scene"
KINDS = (KIND_LIGHT, KIND_SWITCH, KIND_COVER, KIND_CLIMATE, KIND_SCENE)
