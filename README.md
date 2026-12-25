# TIS Control for Home Assistant

Control your **TIS Control** smart-building system from Home Assistant — locally, with no cloud.

Lights, dimmers, relays, curtains, air-conditioning, scenes, sensors and dry contacts on the TIS bus show up as Home Assistant
devices, and changes made anywhere (wall switches, panels, the TIS app) appear instantly. VRF systems
connected through **TIS-VRF-AC** gateways show every indoor unit on its own.

## Requirements

- A TIS installation with at least one **TIS IP gateway** (IP-COM-PORT, GTY, or an RCU with IP) on the
  same network as Home Assistant.
- For VRF: one or more **TIS-VRF-AC** gateways, reached either over the **TIS bus** through a TIS IP
  gateway (IP-COM-PORT), or on an RS485 line through a USB-RS485 adapter on the Home Assistant machine
  or an RS485-to-Ethernet converter.
- Home Assistant 2026.3 or newer. Home Assistant needs to receive UDP broadcasts on port **6000** from the
  gateway — on Home Assistant OS and a Docker container with host networking this works out of the box.

## Install

**From the Marketplace or HACS** (recommended): open the Marketplace (Home Assistant 2026.11 or newer)
or HACS (older versions), search for **TIS Control** → install → restart Home Assistant.
Or open it straight away:

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=tiscontrol-smart&repository=ha-tis-control&category=integration)

**As a custom repository** (only if the search does not find it): HACS → ⋮ → *Custom repositories* →
add `https://github.com/tiscontrol-smart/ha-tis-control` as an *Integration* → install
**TIS Control** → restart Home Assistant.

**Manually**: copy `custom_components/tis_control` into your Home Assistant `config/custom_components/`
folder and restart.

## Set up

1. **Settings → Devices & services → Add integration → TIS Control → A TIS bus gateway.**
2. Enter the IP address of any TIS IP gateway. Home Assistant asks every module on the network to
   identify itself (read-only — nothing is switched).
3. Choose:
   - **Add the modules that were found** — each module is asked what it is set up for, so relays that
     drive a curtain become a curtain, and relays that belong to an air conditioner are left alone; or
   - **Import from TIS Studio** — paste the `devices.json` from TIS Studio (*Configuration → Home
     Assistant*) to get your real room and channel names, curtains and scenes.

Sites with several IP gateways are handled automatically: the integration learns which gateway each
module sits behind and sends commands there.

To change the gateway address later: **TIS Control → ⋮ → Reconfigure**. Reconfiguring also adds
sensors, and the controls of products an older version did not know. Entities you already have are not changed:
if an older version made two switches of a curtain's relays, delete the TIS gateway entry and add it again.

### VRF indoor units (TIS-VRF-AC)

**Over the TIS bus (simplest):** connect each TIS-VRF-AC's TIS-BUS terminals to the bus of a TIS IP
gateway (IP-COM-PORT) and give every TIS-VRF-AC its own subnet/device address (TIS Device Search). Then
**Add integration → TIS Control → TIS-VRF-AC gateways → Over the TIS bus**, enter the IP gateway's
address and the TIS-VRF-AC addresses (for example `1/180, 1/181`). Each TIS-VRF-AC is asked for its
indoor units; they are numbered 1, 2, 3 … in the gateway's own order. Over the TIS bus each unit offers
on/off, cool, heat, fan and dry, three fan speeds and the setpoint; vanes and fault codes are only
available over Modbus. A TIS bus entry and VRF entries share the same connection on port 6000.

**Over Modbus RTU:**

1. On each TIS-VRF-AC's web page (*Serial settings*, port **A,B**) give it its own Modbus address
   (1, 2, 3 …; factory default 1). Gateways ship at **9600 baud, 8 data bits, even parity, 1 stop bit**
   (8E1); keep the same settings on every gateway of the line. Wire the A,B ports A-to-A and B-to-B on
   one line. The gateway's own network port does not speak Modbus: use a USB-RS485 adapter or an
   RS485-to-Ethernet converter.
2. **Add integration → TIS Control → TIS-VRF-AC gateways**, then choose the USB-RS485
   adapter (for example `/dev/serial/by-id/…`) or the converter's IP address and port. A transparent
   converter passes Modbus RTU as it is; a Modbus TCP converter translates it. Choose the parity the
   gateways use (even unless changed); a converter's serial side is set on the converter.
3. Enter the gateways' addresses (for example `1-4`) and the outdoor unit addresses to search (the AA
   of the unit addresses AA-BB shown on the gateway's web page; `0-7` covers most systems). Home Assistant reads each gateway's capabilities
   and every indoor unit it reports, and shows what it found before adding them.

Each indoor unit becomes a device with a climate entity (on/off, mode, setpoint, fan speed, up-down and
left-right vanes, room temperature), a **Fault** sensor and a **Fault code** sensor. Only the modes,
fan speeds and vanes the VRF system reports as supported are offered. Units are read every 10 seconds,
so changes made on wall controllers appear within that time.

VRF support is new. The TIS bus route has been checked on a TIS-VRF-AC in its simulator mode; the
Modbus route against a software simulator of the gateway's documented Modbus table. Please report what
you see on your system.

## Supported

| TIS | Home Assistant |
|---|---|
| Dimmer channels (DIM-…, DMX) | Light with brightness and fade |
| Relay channels (RLY-…, RCU-…) | Switch (use *Show as → Light* for lighting) |
| Wall panels, couplers and thermostats with relays or dimmers (VEN-…, TIT-…, EON-…, TER-…, MRS-…, LUNA-…, IO-…, TRITRON-…, ACM-…, ADS-…) | Switch or light per channel, following the panel's own output setting |
| Two relays set up as a curtain | Cover: open / close / stop |
| Curtain channels | Cover: open / close / stop |
| Curtain and roller motors, projector lift (TIS-M3, TIS-M7, TIS-TM-120, PRJ-LFT) | Cover, with position where the motor reports it |
| HVAC modules (HVAC6-3A-T) | Climate: power, mode, fan, setpoint; what it is doing now (cooling, heating, fan, idle) while **Stand Alone** is on; room temperature if the module has a sensor. A module set to °C or °F is shown in the unit you use, with the setpoint limits stored in the module |
| Thermostats and touch panels with air conditioning (VEN-AC-…, MER-AC-…, LUNA-TFT, …) | Climate: power, mode (with dry), fan, setpoint, room temperature |
| Infrared AC controllers (AUTO-IRE-T, ES-IR, OS-MMV2-IRE) | Climate; the air conditioner's infrared codes must already be set up in the module |
| Floor heating of thermostats and AC-6VAL-6T / TIS-4T-IN zones | Climate per zone: on/off, setpoint, room temperature |
| AC wall panels from a TIS Studio list | Climate: power, mode, fan, setpoint |
| Air purifier (TIS-AIR-PURIFIER) | Fan with 8 speeds and modes, ioniser and UV switches, PM2.5 and filter life |
| Dehumidifier (TIS-AIR-DEHUMIDIFIER) | Dehumidifier with target humidity and modes, ioniser and child lock switches, tank full |
| Fan module (TIS-FAN-4CH) and the fan output of TRITRON panels | Fan with 3 speeds |
| Devices paired with a TIS-ZIG-PORT | Lights (dimming, colour, white tone), curtains with position; door, motion, smoke, gas and water sensors; battery |
| Security modules (TIS-SEC-SM, TIS-SEC-PRO) and the security area of Zigbee gateways | Alarm panel per area: away, home (TIS *Day*), night, vacation, disarm |
| Bus audio (AMP-5S1Z-MTX) | Media player: play, stop, volume, radio station |
| Radiator valves (TIS-TRV-16CNV) | Room temperature, setpoint and battery voltage (reading only) |
| Scenes | Button |
| Dry contacts / digital inputs (RCU-…, input modules) | Binary sensor, on when the contact is active |
| Motion (10-function and TIS-BEE sensors), occupancy (TIS-BEE) | Binary sensor |
| Temperature, humidity, light level, where the sensor gives them | Sensor |
| Air quality (TIS-HEALTH-CM) | Temperature, humidity, and CO2, VOC and CO levels from 1 to 5 |
| Weather station (TIS-WS-71) | Temperature, humidity, wind speed and direction, UV index |
| Energy meter (MET-EN-1PH) | Voltage, current, power, energy |
| VRF indoor units (TIS-VRF-AC) | Climate per unit, fault and fault-code sensors |

## Known limitations

- Only some motors report a position. Other curtains show the last movement.
- **New in 0.4.0b8, not checked on every product yet:** wall-panel outputs, thermostats, infrared AC
  control, floor heating, motors, the air purifier and dehumidifier, the weather station, the energy meter,
  fans, security, audio, radiator valves and the control of Zigbee devices follow TIS's own definitions but
  have been tested with simulated modules only. Reading Zigbee devices has been checked on a real
  TIS-ZIG-PORT. Try each one while you can see the equipment, and please report what you see.
- **Security:** anyone who can use your Home Assistant can arm and disarm, without a code. The alarm panel
  shows how an area is armed, **not** that an alarm is going off. Do not rely on it to be told of one. The
  security area of a Zigbee gateway is added disabled; enable it if you use it.
- Bus audio does not report whether it is playing, so Home Assistant shows its own last command.
- Modules with several air conditioners show the first one.
- Not supported yet: the water valve (TIS-ZIG-VALVE), the value of analog inputs, devices paired with a
  TIS-ZIG-WF-GTY-V4 or V5, and setting radiator valves. Panels and hotel units that only have buttons have
  nothing to control; use them in TIS as before.
- The values of an AC wall panel from a TIS Studio list appear once they have been changed or broadcast on the bus at least once.
- An HVAC module only moves its outputs on a command from Home Assistant when its **Stand Alone** setting is
  on. While it is off, Home Assistant shows a message under **Settings → Repairs**.
- Sensors and contacts are read every 10 seconds. Models that announce a change by themselves show it at
  once; on the others, a contact closed for less than that can be missed.
- A contact set as normally closed in the module is on when open. Its attributes always show whether the
  contact itself is open or closed.
- The light level arrives together with a change of motion, so it stays unknown until someone first walks by.
- Sensor support is new: the occupancy and humidity layouts come from the TIS documentation and app and
  have not been checked on a module yet. Please report what you see on your system.
- VRF: the auto, sleep and other special modes some brands have are shown but cannot be set (the
  gateway's Modbus table has no value for them). Units added to the VRF later need the line to be
  deleted and added again. Over the TIS bus, automatic mode and automatic fan are not offered yet.

## Removing

**Settings → Devices & services → TIS Control → ⋮ → Delete**, then remove it in the Marketplace (or HACS)
where you installed it.

## Troubleshooting

- **No modules answered**: check the gateway IP, and that Home Assistant is on the same network and can
  receive UDP port 6000 (Docker: use host networking).
- **A module shows unavailable**: it stopped answering status reads. Check its bus connection; it comes
  back by itself. Large sites are read four modules at a time, so every module gets its answer in.
- **"Could not send the command to the TIS bus"**: the integration's bus connection is closed. Reload it
  (TIS Control → ⋮ → Reload).
- **VRF: "No answer from gateway …"**: check the address on its web page, A/B wiring, and that nothing
  else on the RS485 line uses the same address.
- **Download diagnostics** (TIS Control → ⋮) and attach the file when opening an issue.

## How it works

The integration uses [tis-smartbus](https://github.com/tiscontrol-smart/tis-smartbus), an async Python
library for the TIS SmartBus over UDP, and [pymodbus](https://github.com/pymodbus-dev/pymodbus) for the
TIS-VRF-AC gateways. Everything stays on your local network.

## License

Apache-2.0 © TIS Control
