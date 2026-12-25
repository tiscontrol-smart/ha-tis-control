"""Constants for TIS Control."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "tis_control"

CONF_DEVICES = "devices"
CONF_STUDIO_JSON = "studio_json"

# Modules that announce their changes are updated instantly; the poll only heals missed broadcasts.
POLL_INTERVAL = timedelta(seconds=30)
# An HVAC module reports what it calls for a moment after it accepted a command.
HVAC_SETTLE = 3
# Sensors and contacts are read more often: not every model announces a change by itself.
SENSOR_POLL_INTERVAL = timedelta(seconds=10)

# How many status reads may wait for a reply at once. The bus runs at 9600 baud: a read and its reply take
# about 70 ms including the gap the gateway leaves between frames, so firing every module at once would
# leave the last replies of a 30-module site outside the read timeout. Four at a time keeps each read's
# wait near 0.3 s and still reads 60 modules in about 4 s, well inside POLL_INTERVAL.
MAX_PARALLEL_READS = 4

# A busy bus loses some replies (measured on a real site: a controller polling its own subnet every second
# costs other readers many of theirs). A failed read is retried once at once, and a module that answered
# before only counts as gone after this many polls in a row without an answer.
READ_ATTEMPTS = 2
MISSES_BEFORE_UNAVAILABLE = 2

# The same busy bus loses commands too (measured: 2 in 10). A module confirms a channel command within
# about 0.1 s, so a command without a confirmation is sent again; setting a level twice is harmless.
SEND_ATTEMPTS = 3
CONFIRM_TIMEOUT = 0.5

# Long enough to also catch modules that only show up through their own periodic broadcasts.
DISCOVERY_TIMEOUT = 8.0

# Entity kinds in a device list (same names as TIS Studio's Home Assistant export).
KIND_LIGHT = "light"
KIND_SWITCH = "switch"
KIND_COVER = "cover"
KIND_CLIMATE = "climate"
KIND_SCENE = "scene"
KINDS = (KIND_LIGHT, KIND_SWITCH, KIND_COVER, KIND_CLIMATE, KIND_SCENE)
# Found by asking the modules, never part of a TIS Studio export.
KIND_SENSOR = "sensor"
KIND_BINARY_SENSOR = "binary_sensor"
KIND_FAN = "fan"  # an air purifier, or a fan output
KIND_HUMIDIFIER = "humidifier"  # a dehumidifier
KIND_OPTION = "option"  # an on/off function of one of those two, shown as a switch
KIND_ALARM = "alarm"  # an area of a security module
KIND_MEDIA_PLAYER = "media_player"

# A config entry is either a TIS bus gateway (no CONF_KIND, as entries made before VRF support) or a line
# of TIS-VRF-AC gateways reached over Modbus.
CONF_KIND = "kind"
KIND_VRF = "vrf"
CONF_CONNECTION = "connection"
CONF_SERIAL_PORT = "serial_port"
CONF_BAUDRATE = "baudrate"
CONF_PARITY = "parity"
CONF_GATEWAYS = "gateways"
CONF_SLAVES = "slaves"
# TIS bus addresses (subnet/device) of TIS-VRF-AC gateways reached over the TIS bus.
CONF_MODULES = "modules"
CONF_SYSTEMS = "systems"
CONF_UNITS = "units"
CONF_CAPABILITIES = "capabilities"
