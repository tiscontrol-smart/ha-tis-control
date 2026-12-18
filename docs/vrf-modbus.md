# VRF through TIS-VRF-AC gateways (Modbus RTU)

Notes for whoever tests and releases this. Source: *TIS VRF-AC modbus Protocol* (14 pages, 2023).

## What was built

- **One climate entity per indoor unit** (address AA-BB behind one gateway): on/off, mode, setpoint, fan
  speed, up-down vane, left-right vane, room temperature. Only what the gateway's capability words say
  the VRF system supports is offered (modes, fan speeds, vanes, setpoint limits).
- **Fault** (problem sensor: the fault bit, or a fault code other than 0) and **Fault code** (diagnostic)
  per unit.
- **Setup**: *Add integration → TIS Control → A line of TIS-VRF-AC gateways* → USB-RS485 port (baud
  rate, parity: even by default), or an RS485-to-Ethernet converter (transparent "RTU over TCP", or Modbus TCP) → gateway addresses (Modbus
  slave ids) → outdoor unit addresses to search. It reads each gateway's capabilities, finds the units,
  shows the count per gateway, then adds them. A gateway that does not answer is named in the error.
- **Polling**: every 10 s, one gateway after the other, consecutive units in one read (up to 20 units =
  120 registers per read). A full gateway (32 units) is 2 reads. Four full gateways (128 units) are
  8 reads, about 1.9 s of line time at 9600 baud 8E1 (11 bits a byte), so the line is busy about 19 %
  of the time and
  commands get through in between (one request on the line at a time).
- **Lost replies**: a read without answer is asked again once; a unit is marked unavailable only after
  two cycles in a row without an answer. A command without a confirmation is sent again once, then the
  user sees an error.
- **After a command** the card shows the new value at once and keeps it for up to 20 s until the unit
  reports it, so a poll that still sees the old value (the gateway is still passing the command to the
  VRF) does not flip the card back.
- **Transport layer** (`vrf/transport.py`): the hub and entities only call `read_capabilities`,
  `read_units` and `write`. Modbus is one implementation (`vrf/modbus.py`), the TIS bus the other
  (`vrf/tisbus.py`, see below). The register meanings live in `vrf/model.py`, separate from both.
- **Simulator** (`tests/vrf_simulator.py`): a pymodbus server that answers like the document's table,
  up to 4 gateways with 32 units per system. It can lose requests, refuse unknown addresses, hold
  commands without applying them, and counts requests and line bytes. It can also run on its own:
  `python tests/vrf_simulator.py --port 5020 --units 1:0-0..0-31` (needs the test environment).

## Facts from a real TIS-VRF-AC on the bench (2026-12-16)

Firmware 139.71.00.00.007, LAN 192.168.1.251, web user admin. The web page's API answers
`GET /cgi-bin/api.html?f=N` in HTTP/0.9 (curl needs `--http0.9`). No Modbus frame has been exchanged
with it yet: no USB-RS485 adapter was connected.

- **Line settings differ from the document.** Serial settings (f=9) list three RS485 ports. Port 0,
  "A,B (Intelligence)", is the Modbus port: address 1, 9600 baud, 8 data bits, **even parity**, 1 stop
  bit (8E1; the document says 8N1). Port 1 "A1,B1 (Fresh air)" is 4800 8E1, port 2 "A2,B2 (Floor
  heating)" 9600 with parity 1 (odd). Parity codes on the page: 0 none, 1 odd, 2 even. The setup form
  has a parity choice, even by default.
- **The outdoor address AA starts at 1 here.** With its built-in simulator on (f=24: brand 255, 8 units,
  maximum 32) the gateway lists its units (f=17) as outdoor 1, indoor 0-7, i.e. 1-0 to 1-7, so their
  status starts at register (1×32+0)×6 = 192. Discovery searches outdoor addresses 0-7 by default and
  assumes nothing about 0-0; a test covers units 1-0 to 1-7.
- **No Modbus on the LAN port.** TCP 502 is refused; TCP 9999 accepts a connection but answers neither
  Modbus TCP nor RTU-over-TCP (it is the gateway's own TCP protocol). Modbus goes through the A,B port
  with a USB-RS485 adapter or an RS485-to-Ethernet converter.
- **Per-unit locks and limits exist on the web API, not in the Modbus document.** f=17 shows per unit
  OnoffLock, tempLock, modeLock, highestVal, lowestVal (setpoint limits), MainRmc, FlowDirection1/2,
  grp and nm (name); f=18 controls a unit, f=21 sets locks and limits, f=33 sets MainRmc. Not used:
  a possible later source for remote-controller locks, per-unit setpoint limits and unit names.

## Proven only against the simulator

All of it. 30 new tests (60 in total, all passing), including:

- The bytes we send are **byte-for-byte the document's example frames**, CRC included
  (`01 06 0F A0 00 01 4B 3C` power on, setpoint 19, mode heat, fan low, and the read
  `01 03 00 C0 00 06 C5 F4`).
- The document's status and capability examples decode as the document says.
- Read, write, capability filtering, faults, one lost reply, two lost replies, a gateway that goes
  silent and comes back, a line that is down at start-up, a full line of 4 × 32 units in 8 reads.

The simulator follows our reading of the document, so it cannot catch a misreading of the document.

## What needs a real TIS-VRF-AC on the bench

The gateway has a built-in AC simulator mode on its web page (factory IP 192.168.1.251), so no VRF is
needed for most of this. Connect it through a USB-RS485 adapter (or a converter) and:

0. **First Modbus read at 9600 8E1** through a USB-RS485 adapter on A,B, with the gateway's simulator
   on: the 8 units 1-0 to 1-7 should be found with outdoor addresses `0-7` (or `1`).
1. **What an empty address reads.** We assume an address with no unit reads six zeros, and count a
   unit as present when its setpoint or room temperature is not zero. Check with the simulator mode on
   and with a few addresses unused. If empty addresses read something else, `UnitStatus.present`
   must change.
2. **Capability words 8000-8004**: check the bit order. The document's table puts heat at bit 1 and dry
   (dehumidification) at bit 4 of word 8001, which is a different order from the mode values (cool 1,
   dry 2, fan 4, heat 8). Its example (0x0017 = dry, fan, heat, cool) agrees with the table, so that is
   what is coded. Fan speeds: bit 0 high, 1 medium, 2 low, 5 auto (example 0x27).
3. **Capabilities are per gateway**: there is one set at 8000-8004 with no unit address in it, so a
   gateway with mixed indoor unit types gives all of them the same options. Check whether the gateway
   reports the system it is connected to.
4. **Vane word**: the document gives 0x00 swing, 0x01-0x06 left-right positions, 0x10-0x60 front-rear
   positions and 0x42 = front-rear 4 + left-right 2. We read the high nibble as up-down (0 = swing,
   1-6 = position) and the low nibble as left-right. Check what a unit does with each value, and
   whether writing 0x00 to a unit without vanes is harmless (fan changes write the vane byte back as
   it was read).
5. **How long a command takes to show in the status words** (the 20 s hold above), and whether power
   on + mode in two writes is accepted in that order (mode first, power last).
6. **Reply delay of the gateway**: we wait 1 s for a reply. Measure a 120-register read; if it is slow,
   the cycle time grows.
7. **Status mode values other than 1, 2, 4, 8**: the document also lists 0x03 fresh air, 0x05 automatic,
   0x06 sleep. They show as an unknown mode with the raw value in the `mode_code` attribute; there is no
   control value for them.
8. **Fault code meaning** depends on the brand (the document only gives 0x01 = drain pump fault).
9. **Four gateways on one line**: different slave ids, the same baud rate and parity on all of them,
   termination, and nothing else on the line using the same ids.
10. A real install of the branch in Home Assistant: pymodbus is now a requirement (`pymodbus>=3.10,<4`;
    Home Assistant pins its own version, tested here with 3.13.1). pyserial comes with Home Assistant.

## Where the document is unclear or wrong

- Status table, word 5 is labelled "Setting temperature", but its text and its example say **fault
  code**. Coded as fault code.
- Page 2 table: unit 0-1 lists registers "5,7,8,9,10,11"; it is 6-11 by the formula.
- Page 9 example `01 03 00 00 00 0C C5 F4`: the CRC is wrong (it is `45 CF`; `C5 F4` belongs to the
  read at 00 C0 on page 8). The reply's CRC `DC DA` does not match its bytes either.
- Word 8001 also lists "warm up", "automatic", "sleep", "sterilisation", "fast dry", and word 8002
  "medium-high" and "medium-low", none with a control value. They are not offered.
- Nothing on what a write to an address with no unit, or a value the unit does not support, does.
- No lock, schedule or wall-controller-disable registers.

## Not done

- Units added to the VRF later: delete the VRF line and add it again (no re-scan button yet).
- Changing the serial port or converter address: same (reconfigure is refused for a VRF line).
- pymodbus logs an ERROR line for every lost reply; on a noisy line that is many lines.
- The TIS-bus transport.

## The TIS bus route (`vrf/tisbus.py`)

A TIS-VRF-AC also sits on the TIS bus with its own subnet/device address. These commands were read
from TIS's configuration tool ("AC Status" page) and checked on a TIS-VRF-AC (firmware
139.71.00.00.007, simulator mode, 8 units) through an IP-COM-PORT, against the gateway's web page:

| Command | Content | Reply |
|---|---|---|
| Read unit N | `0x201E [00 01 N]` | `0x201F [00 01 N, on, -, -, setpoint, mode, fan, room]` |
| Set unit N | `0x201E [01 01 N, on, mode, fan, setpoint, mode, fan, 00]` | `0x201F [01 01 N, F8]` |
| List units | `0x2024 [8E]` | `0x2025 [8E, ?, count, N…]` |

- N is the unit's number on that gateway, from 1. Bytes 4 and 5 of the read reply echo the last
  command (they read 0 while the unit is off); bytes 7 and 8 hold what the unit really runs, so those
  are used.
- Mode: 0 cool, 1 heat, 2 fan, 4 dry. Fan: 1 high, 2 medium, 3 low. Setpoint and room in °C.
  3 (automatic) and fan 0 (automatic) are accepted, but the simulator kept running cool and low, so
  they are not offered.
- A command always carries the whole state, so the transport fills in what the command does not change
  from the last read (and reads first if it has none).
- After a command the read keeps showing the old state for one to a few seconds; the hub's 20 s hold
  covers it. A read is about 0.3 s, so a gateway with 32 units takes about 10 s per cycle.
- The TIS bus gives no capabilities, faults, master unit or vanes: every gateway reports cool, heat,
  fan and dry, three fan speeds and 16-30 °C.
- `bus.py` shares one UDP 6000 socket between the TIS bus entry and VRF entries; two sockets on the
  same port would each miss replies the other received.
- Not used yet: unit names (`0x2024 [90 n]` read, `[91 n + 20 characters]` write) and the change
  notices `0xE3DB`.
