# Samsung Appliances BLE for Home Assistant

[![HACS: custom repository](https://img.shields.io/badge/HACS-custom%20repository-41BDF5.svg)](https://hacs.xyz/docs/faq/custom_repositories/)
[![Validate](https://github.com/ciaran-png/ha-samsung-ble/actions/workflows/validate.yml/badge.svg)](https://github.com/ciaran-png/ha-samsung-ble/actions/workflows/validate.yml)
[![Tests](https://github.com/ciaran-png/ha-samsung-ble/actions/workflows/ci.yml/badge.svg)](https://github.com/ciaran-png/ha-samsung-ble/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Local, read-only state for Samsung appliances, decoded from the Bluetooth LE
advertisements they already broadcast. No Samsung account, no cloud, no Wi-Fi
onboarding, no certificates and no connection to the appliance.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png">
    <img src="docs/images/dashboard-light.png" alt="Home Assistant dashboard with a Samsung refrigerator, washer, oven, air purifier and robot vacuum" width="860">
  </picture>
  <br>
  <sub>The refrigerator values come from recorded frames. The washer, oven, air purifier and robot vacuum tiles use synthetic frames built from the documented layouts.</sub>
</p>

> [!IMPORTANT]
> **This integration is read-only.** The broadcasts carry state, not commands,
> so there is nothing here that can change a setpoint or start a cycle. If you
> also want control, use [SmartThings](https://www.home-assistant.io/integrations/smartthings/)
> (cloud; since December 2026 it needs a paid SmartThings developer plan, see
> [Nabu Casa's notice](https://www.nabucasa.com/news/2026-12-15-smartthings-to-home-assistant/))
> or [`localthings`](https://github.com/mbillow/localthings) (Wi-Fi LAN) next
> to it. They do not conflict; see [Coexistence](#coexistence).

## Contents

- [What it does](#what-it-does)
- [How well is it tested?](#how-well-is-it-tested)
- [Screenshots](#screenshots)
- [Requirements](#requirements)
- [Installation](#installation)
- [Setup](#setup)
- [Entities](#entities)
- [Example automation](#example-automation)
- [Limitations](#limitations)
- [Coexistence](#coexistence)
- [How it works](#how-it-works)
- [Troubleshooting](#troubleshooting)
- [Help verify your appliance](#help-verify-your-appliance)
- [Development](#development)

## What it does

The Samsung refrigerator this was developed on broadcasts a short status frame
over Bluetooth LE several times a second, and the same frame format is
documented for 23 other appliance types. Samsung calls the feature Device Quick
Control (DQC); Galaxy phones use it to show a status banner for a nearby
appliance. The frame is a public broadcast: any Bluetooth receiver in range can
read it.

This integration listens for those frames through Home Assistant's Bluetooth
stack and turns them into entities:

- **Refrigerators:** the fridge and freezer temperature shown on the panel
  (the setpoint, not a probe reading), door open or closed, Power Cool and
  Power Freeze.
- **Washers, dryers, dishwashers and AirDressers:** operation status, remaining
  time, progress and cycle phase.
- **Ovens, ranges, microwaves and cooktops:** whether the appliance is cooking.
- **Air conditioners, air purifiers and dehumidifiers:** power.
- **Robot vacuums:** run state and charging state.

24 appliance type codes are recognised: 1 verified on hardware, 18 implemented
from protocol research and 5 identified only. See [How well is it tested?](#how-well-is-it-tested)

Because it only listens, it should work with any Bluetooth adapter Home
Assistant can use, including non-connectable [ESPHome Bluetooth proxies](https://esphome.io/components/bluetooth_proxy/),
and updates arrive as soon as the appliance changes its broadcast.

## How well is it tested?

Read this before you rely on it. Support was developed against one appliance;
the other appliance types are implemented from protocol research and have not
been checked on real units.

| Status | Appliance types | What that means |
| --- | --- | --- |
| **Verified on hardware** | Refrigerator (one model: `RF25C5551SR/AA`, French door) | Temperatures, a setpoint change, door open/close, Power Cool and Power Freeze were captured over the air and are replayed in this repository's tests. Power Cool, Power Freeze and the setpoint change were also captured through an ESPHome Bluetooth proxy. |
| **Implemented from protocol research, not yet seen on real hardware** | Cube and kimchi refrigerators, wine cellar, washer, dryer, washer-dryer combo, AirDresser, dishwasher, range, oven, microwave, cooktop, air conditioner, system air conditioner, air purifier, air purifier humidifier, dehumidifier, robot vacuum | Entities are created from the documented layouts, but nobody has confirmed them against a real unit. Expect corrections. |
| **Identified only** | Shoe care, microplastic filter, air sensor, hood, water purifier | The appliance is recognised and can be added, but only diagnostic entities are created because the status layout is unknown. They are disabled by default, so the device shows no entities until you enable one. |

Details worth knowing even for the verified refrigerator:

- The Power Cool and Power Freeze captures are logs of each change of the
  status frame, timed to the second, without signal strength or per-packet
  timing. The door and setpoint captures hold every received frame.
- Celsius, FlexZone and the "not onboarded" state are implemented from
  protocol research and have not been seen on hardware: the refrigerator
  tested is a three-door model without a FlexZone compartment, set to
  Fahrenheit and already registered. The tests for them use constructed
  frames. Treat FlexZone in particular as experimental until someone with a
  four-door model confirms it.
- Captures were made on macOS and through an ESPHome Bluetooth proxy (ESP32,
  ESPHome 2026.7.3, active scanning). Delivery through Linux BlueZ adapters
  is handled according to how that stack is documented to behave and is
  covered by tests with simulated advertisements, not by a capture from that
  platform. A proxy that scans passively has not been captured either.

If you own any other Samsung appliance, a diagnostics download is enough to
confirm or fix its support. See [Help verify your appliance](#help-verify-your-appliance).

## Screenshots

**Discovery.** Appliances in range show up on their own, named by type and, when
the scanner receives it, the last four characters of the serial number.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/discovery-dark.png">
    <img src="docs/images/discovery-light.png" alt="Two discovered devices: Samsung Refrigerator (7C4E) and Samsung Washer" width="720">
  </picture>
</p>

**Refrigerator.** The device page and the door-open view are driven by frames
recorded from a real `RF25C5551SR/AA`. The Power Cool view uses the frame
captured on the same refrigerator with Power Cool switched on.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/device-refrigerator-dark.png">
    <img src="docs/images/device-refrigerator-light.png" alt="Refrigerator device page: door closed, freezer 0 °F, fridge 37 °F, Power Cool and Power Freeze not running" width="760">
  </picture>
</p>

| Door open | Power Cool running, fridge temperature kept |
| :---: | :---: |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/fridge-door-open-dark.png"><img src="docs/images/fridge-door-open-light.png" alt="Refrigerator sensors with the door open" width="380"></picture> | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/fridge-power-cool-dark.png"><img src="docs/images/fridge-power-cool-light.png" alt="Refrigerator sensors with Power Cool running and the fridge temperature still shown" width="380"></picture> |

**Other appliances.** These four screenshots use synthetic frames built from
the documented layouts, because no captures of these appliances exist yet. They
show which entities you get, not proof that a real unit behaves this way.

| Washer | Oven |
| :---: | :---: |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/device-washer-dark.png"><img src="docs/images/device-washer-light.png" alt="Washer device page" width="380"></picture> | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/device-oven-dark.png"><img src="docs/images/device-oven-light.png" alt="Oven device page" width="380"></picture> |
| **Air purifier** | **Robot vacuum** |
| <picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/device-air-purifier-dark.png"><img src="docs/images/device-air-purifier-light.png" alt="Air purifier device page" width="380"></picture> | <picture><source media="(prefers-color-scheme: dark)" srcset="docs/images/device-robot-vacuum-dark.png"><img src="docs/images/device-robot-vacuum-light.png" alt="Robot vacuum device page" width="380"></picture> |

## Requirements

- Home Assistant 2026.10 or newer (tested against 2026.10.4 and 2026.12.3).
- The [Bluetooth integration](https://www.home-assistant.io/integrations/bluetooth/)
  with at least one scanner in range of the appliance: a local adapter or an
  ESPHome Bluetooth proxy. Passive scanning is enough.
- A Samsung appliance that broadcasts DQC frames. Which models do is not
  known; the quickest test is to install the integration and see whether the
  appliance is discovered.

Nothing in the broadcast depends on Wi-Fi or a SmartThings registration, but
the only appliance tested was registered and online, so treat working without
them as expected rather than proven.

## Installation

### HACS

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=ciaran-png&repository=ha-samsung-ble&category=integration)

1. In HACS, open the menu and choose **Custom repositories**.
2. Add `https://github.com/ciaran-png/ha-samsung-ble` with the type **Integration**.
3. Install **Samsung Appliances BLE** and restart Home Assistant.

On Home Assistant 2026.11 and newer the built-in Marketplace takes the place of
HACS. The button above opens this repository there too, or go to **Settings →
Marketplace**, choose **Add from link** and paste the address above. Adding a
repository this way needs the Marketplace to be connected to GitHub.

### Manual

Copy `custom_components/samsung_ble` into the `custom_components` folder of
your Home Assistant configuration and restart.

## Setup

Appliances in range are discovered automatically. Go to **Settings → Devices &
services**, find the appliance under **Discovered** and select **Add**.

To add one by hand, select **Add integration**, search for **Samsung Appliances
BLE** and pick the appliance from the list, which is sorted with the strongest
signal first. Only Samsung appliances are listed; Samsung TVs, earbuds and tags
use the same Bluetooth company identifier and are filtered out.

There is nothing to configure. The name includes the last four characters of
the serial number when an active scanner has received them, for example
`Samsung Refrigerator (7C4E)`. With passive scanners the name is
`Samsung Refrigerator`.

### Is it yours?

Bluetooth does not stop at walls, so in an apartment building Home Assistant
can also hear appliances that belong to other households. The setup dialog
gives you three ways to tell them apart before anything is added:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/setup-confirm-dark.png">
    <img src="docs/images/setup-confirm-light.png" alt="Setup dialog showing signal strength, the scanner that received the appliance, its Bluetooth address, and the choices Check that it is yours first and Add it now" width="560">
  </picture>
</p>

- **Signal strength and scanner.** The dialog shows how strongly the appliance
  was last received, by which of your adapters or proxies, and how many
  seconds ago. Your own kitchen appliance next to a proxy is typically
  stronger than about -70 dBm; one weaker than about -80 dBm is usually some
  distance away or behind walls. The appliance broadcasts several times a
  second, so a reading that is minutes old means that scanner has not heard
  it since.
- **Serial number.** When the name ends in four characters in parentheses,
  they are the last four characters of the serial number printed on the
  appliance's label.
- **Check that it is yours first.** Home Assistant asks you to operate the
  appliance (open a refrigerator door and leave it open, pause the washer,
  switch the air purifier on or off) and waits up to 90 seconds for that
  appliance's broadcast to change. It is added only when it does. Values that
  change continuously while a cycle runs, such as remaining time, do not
  count. A change shows that somebody operated the appliance during those 90
  seconds or in the 20 seconds before them, not who: a cycle that ends by
  itself, or a neighbor using their own appliance in that window, passes too.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/setup-verify-dark.png">
    <img src="docs/images/setup-verify-light.png" alt="Progress dialog asking to open a door of the appliance and leave it open until the step finishes, at most 90 seconds, while waiting for it to report a change" width="560">
  </picture>
</p>

**Add it now** skips the check. If the check times
out you can try again or add the appliance anyway. The check has only been
confirmed with a refrigerator door; for other appliance types it relies on
layouts that have not been seen on real hardware, so it may time out on an
appliance that is yours.

An appliance that is not yours can be dismissed with **Ignore** on its card
under **Discovered**. Home Assistant then stops offering it.

## Entities

Entities are created from what the appliance actually broadcasts. A
refrigerator without a FlexZone compartment gets no FlexZone sensor.

### Refrigerators and wine cellars

| Entity | Type | Notes |
| --- | --- | --- |
| Fridge temperature | Sensor (temperature) | See [Limitations](#limitations): this is the displayed value, which follows the setpoint. |
| Freezer temperature | Sensor (temperature) | |
| FlexZone temperature | Sensor (temperature) | Only on models that broadcast a third compartment. Experimental: not yet confirmed on hardware. |
| Door | Binary sensor (door) | One value for the whole appliance. |
| Power Cool | Binary sensor (running) | |
| Power Freeze | Binary sensor (running) | |

Temperatures use the unit the appliance broadcasts, °F or °C, and Home
Assistant converts them to your preferred unit.

### Washers, dryers, dishwashers, AirDressers and washer-dryer combos

| Entity | Type | Notes |
| --- | --- | --- |
| Operation status | Sensor (enum) | Ready, Paused, Running. |
| Remaining time | Sensor (duration, minutes) | |
| Smart Control | Binary sensor | Whether remote control is enabled on the appliance. |
| Progress | Sensor (%) | Newer status layout only. |
| Cycle phase | Sensor (enum) | None, Delayed start, Finished. Newer status layout only. |
| Power | Binary sensor (power) | Newer status layout only. |

### Ovens, ranges, microwaves and cooktops

| Entity | Type | Notes |
| --- | --- | --- |
| Cooking | Binary sensor (heat) | |
| Cooking state | Sensor (enum) | Standby, Cooking. |
| Smart Control | Binary sensor | Cooktops only. |
| Cavity type | Sensor (enum, diagnostic) | Ovens and ranges with the newer status layout. |

### Air conditioners, air purifiers and dehumidifiers

| Entity | Type |
| --- | --- |
| Power | Binary sensor (power) |

### Robot vacuums

| Entity | Type | Notes |
| --- | --- | --- |
| Vacuum state | Sensor (enum) | The states mirror which buttons Samsung's banner would offer (for example "Ready to start"), because that is all the broadcast encodes. |
| Charging state | Sensor (enum) | |

### Diagnostics

Disabled by default. Signal strength is always created; Appliance type needs a
status frame; Setup ID, Hardware MAC address and SmartThings onboarded need an
identity frame, which some active scanners do not pass on (see
[How it works](#how-it-works)).

| Entity | Notes |
| --- | --- |
| Signal strength | RSSI of the appliance, updated when it moves by 5 dB or more and at least once a minute. |
| Appliance type | The type the appliance reports. |
| Setup ID | Samsung's onboarding model code, for example `RE06`. |
| Hardware MAC address | The MAC address carried in the identity frame. |
| SmartThings onboarded | Whether the appliance reports being registered to an account. |
| Quick Control popup | Refrigerators only: whether the appliance asks phones to show a banner. |

**Download diagnostics** on the device page is separate from these entities
and needs none of them enabled. The download contains the latest raw status
frame received from the appliance, also when it could not be decoded, the
decoded state and the value each entity currently holds. See
[Help verify your appliance](#help-verify-your-appliance).

## Example automation

Notify when the refrigerator door has been open for five minutes. This uses
only the hardware-verified door state. Replace the entity and the notify action
with your own.

```yaml
automation:
  - alias: "Refrigerator door left open"
    triggers:
      - trigger: state
        entity_id: binary_sensor.samsung_refrigerator_door
        to: "on"
        for: "00:05:00"
    actions:
      - action: notify.mobile_app_your_phone
        data:
          message: "The refrigerator door has been open for five minutes."
```

## Limitations

- **Read-only.** There is no way to control the appliance over this channel.
- **Refrigerator temperatures are what the panel shows, not a probe reading.**
  In the captures the value followed a setpoint change within seconds, with
  no cooling time in between, so it tracks the setpoint. Use it to see what the appliance is set
  to, not to detect a warm fridge.
- **One door state per refrigerator.** The broadcast does not say which door or
  drawer is open. If the appliance sends a door value that is not documented,
  the door sensor keeps its last state.
- **After a Home Assistant restart, most entities start as unknown.** They
  update with the appliance's next status broadcast, normally within a few
  seconds. Only the temperatures are restored from before the restart.
- **Power Cool and Power Freeze hide the temperature.** While either runs, the
  appliance replaces that compartment's temperature with a mode icon. The
  sensor keeps its last value until the temperature comes back, including
  across a Home Assistant restart.
- **A temperature can read unknown.** That happens if the appliance sends an
  invalid value for a compartment, or stops broadcasting it without showing a
  mode icon. It recovers when the value is broadcast again.
- **A change can take several seconds to show.** In six changes made from
  the SmartThings app, the new state reached an ESPHome proxy between 1 and
  10 seconds after the tap, which includes the time the command took to
  reach the appliance. While nothing changed, the proxy went up to about 15
  seconds between status reports.
- **Bluetooth range.** The appliance must be within range of a scanner. A
  metal appliance body in a kitchen is a poor antenna; a nearby proxy helps.
- **The broadcast is public.** Any Bluetooth receiver in range can read what
  this integration reads. The integration only listens; it does not change
  what the appliance sends.
- **Unverified appliances may be wrong.** See [How well is it tested?](#how-well-is-it-tested)

## Coexistence

The integration never connects to the appliance, so it cannot interfere with
anything that does. It runs alongside the SmartThings integration, the
SmartThings app and `localthings`, and those are what to use for control:

| | Samsung Appliances BLE | [SmartThings](https://www.home-assistant.io/integrations/smartthings/) | [`localthings`](https://github.com/mbillow/localthings) |
| --- | --- | --- | --- |
| Transport | Bluetooth LE broadcasts | Samsung cloud | Wi-Fi LAN |
| Samsung account | Not needed | Required | Not needed, per its documentation |
| Cost | Free | Paid SmartThings developer plan since December 2026 | Free |
| Appliance on Wi-Fi | Not needed (expected, not verified) | Required | Required |
| Setup | Confirm the discovered appliance | See its documentation | Enter the appliance's IP address; some models need extra credentials |
| Control | No | Yes | Yes, where supported |
| Works without internet | Yes | No | Yes, after setup |

## How it works

An appliance alternates two advertisements under Samsung's Bluetooth company
identifier `0x0075`:

| Prefix | Content |
| --- | --- |
| `42 0c` | Identity: manufacturer id (`0AJT` for Samsung Digital Appliances), setup ID, onboarding flag, hardware MAC. |
| `42 1f` | Status: appliance type, layout version, then the state bytes this integration decodes. |

A third value, sent only in the scan response, carries the last four characters
of the serial number.

The integration merges the three into one device. It accepts a device for
setup only after seeing a status frame or an identity frame with the `0AJT`
manufacturer id. Home Assistant keeps one manufacturer value per advertisement,
so on active scanners the scan response can hide the identity frame; when the
scanner provides the raw advertisement, the integration reads the frames from
it directly. An ESPHome proxy reports such a pair as one 62-byte buffer with
the unused bytes zeroed; the capture of one is among the test fixtures.

The decoder lives in [`custom_components/samsung_ble/protocol`](custom_components/samsung_ble/protocol)
and has no Home Assistant dependency.

## Troubleshooting

**The appliance is not discovered.** Check that Home Assistant hears it at all:
go to **Settings → Devices & services → Bluetooth → Configure** and open
**Advertisements**. Rows are listed by address; passive scanners do not receive
a name. Select a row to open its details: an appliance lists manufacturer data
`117` with a value starting `421F` or `420C`. If no row does, the appliance is
out of range or does not broadcast DQC frames.

**An appliance I do not own is listed.** It is within Bluetooth range of one
of your scanners. Select **Ignore** on its card. See [Is it yours?](#is-it-yours)

**The name has no serial number.** The serial tail is only in the scan
response, which passive scanners never request. The name is updated
automatically if an active scanner hears it later, unless you renamed the
device yourself.

**Entities are unavailable.** Home Assistant has not heard the appliance for
several minutes. This is range or the appliance being powered off.

**A value looks wrong.** Download diagnostics from the device page and open an
[issue](https://github.com/ciaran-png/ha-samsung-ble/issues). The Bluetooth
address, hardware MAC and serial number are removed from the download.

## Help verify your appliance

Most appliance types here have never been checked against real hardware. If you
have one:

1. Add the appliance and let it run through a few states (a wash cycle, an
   open door, a mode change).
2. On the device page, select **Download diagnostics** in each state.
3. Open an [issue](https://github.com/ciaran-png/ha-samsung-ble/issues) with
   the files, the model number and what the appliance was doing at the time.

The download contains the latest raw status frame, which carries no
identifier, the decoded values and the value each entity currently holds. That
is enough to confirm a layout or correct it. The frame is included even when
it could not be decoded, as happens with a refrigerator model that arranges
its status differently: no temperature or door entity is created for it, and
the download is what shows why. Should a frame of such a layout contain the
appliance's Bluetooth address, hardware MAC or serial number tail after all,
those bytes are replaced by `**` in the download.

## Development

```bash
python3.14 -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/python scripts/audit_no_secrets.py
```

`requirements_test.txt` sets up the current Home Assistant release. For the
oldest supported release, build the environment with
`pip install -r requirements_test_min.txt` instead; the two do not mix, so use
a fresh virtual environment for each. CI runs the tests on both.

The tests replay the bundled captures of the `RF25C5551SR/AA` through Home
Assistant's Bluetooth stack; see [`tests/fixtures`](tests/fixtures). The
appliance's hardware address and the last four characters of its serial number
in those captures are replaced by made-up values, to keep the appliance's
identifiers out of the repository.

`scripts/audit_no_secrets.py` fails if a hardware address, device identifier,
home directory path, local network address or raw capture file is about to be
committed, including an address embedded in a captured frame. Run it before
opening a pull request; the test suite runs it too.

## License and disclaimer

[MIT](LICENSE). This project is not affiliated with or endorsed by Samsung.
Samsung, SmartThings and related names are trademarks of their owners and are
used here only to describe compatibility.
