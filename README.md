# Polyaire ZoneTouch 3 for Home Assistant

A custom integration for the [Polyaire ZoneTouch 3](https://polyaire.com.au/)
zone controller. It talks TCP directly to the ZoneTouch 3 console on your local
network — no cloud, no extra hardware.

Needs Home Assistant 2024.11 or newer.

## Features

- **Fan entity per zone** — on/off, open percentage and, on zones that support
  it, a *turbo* preset. The console works in 5% steps, so other percentages
  are rounded to the nearest step. Spill status and the actual position of the
  damper, which takes some seconds to get to the percentage that was set, are
  exposed as attributes (`spill_active` and `damper_position`). While the
  damper is moving, `damper_position` can be up to about 10 seconds behind.
- **Temperature sensors** — the console's temperature reading, plus one per
  zone for zones that have their own temperature sensor.
- **Diagnostic sensors** — system ID, installer details, firmware and console
  versions.
- **Diagnostics download** — the parsed state and the raw data last received
  from the console, for troubleshooting. The console's app password, IDs,
  installer details and the names of the system, zones and schedules are
  redacted, there and in the debug log. Part of the system information message
  is undocumented, so look it over before posting it publicly.
- Zones and their names are **discovered automatically** from the console,
  also when they are added later.
- Control commands show **instantly**, and are undone if the console does not
  accept them. Changes the console reports by itself are shown without waiting
  for the next poll.
- **Tolerates Wi-Fi hiccups**: a request that fails is tried again, and
  entities only become unavailable after three missed polls in a row.

## Installation

1. Install the integration in one of these ways:
   - **Marketplace** (Home Assistant 2026.11 or newer): go to
     **Settings → Marketplace**, select **Add from link**, enter
     `DNickson/zonetouch3-homeassistant` and select **Add**. Then open the
     repository in the list and install it. Home Assistant asks you to connect
     a GitHub account if you have not done so yet.
   - **HACS** (older versions): add this repository as a custom repository
     (type: integration) and install it.
   - **By hand**: copy the `custom_components/zonetouch3` folder into the
     `custom_components` folder of your Home Assistant configuration.
2. Restart Home Assistant.
3. Go to **Settings → Devices & Services → Add Integration** and search for
   **ZoneTouch 3**.
4. Enter the console's IP address (shown on the console under
   *System Settings → WiFi Settings*). The default port is 7030.

If the console's IP address changes, choose **Reconfigure** in the menu of the
integration entry and enter the new address.

## What's new in 0.4.0

- Commands show right away, so quick presses of + and − are no longer lost.
- One connection to the console is kept open instead of a new one for every
  poll and command.
- A single missed poll no longer makes all zones unavailable.
- New `damper_position` attribute on the zones.
- Zones and zone temperature sensors added later appear without a restart.
- The console's address can be changed with **Reconfigure**.
- The app password, the hardware ID and the names of zones and schedules are
  now redacted in the diagnostics, and all private details in the debug log.
- Home Assistant 2024.11 is now the minimum version.

## Upgrading from 0.0.x

Version 0.2.0 is a rewrite:

- Configuration moved from `configuration.yaml` to the UI. Remove any
  `fan:`, `sensor:` or `text:` platform entries for `zonetouch3` from your
  YAML configuration, then add the integration via the UI.
- The text entities (System ID, etc.) are now diagnostic sensors, and the
  "Updater" helper entity no longer exists. Old orphaned entities can be
  removed from the entity registry.

## Protocol

The integration keeps one TCP connection to the console open and opens a new
one when it is lost. The console is polled every 10 seconds using the
documented group status (`0x21`) message; zone control uses group control
(`0x20`). Zone names (`0xFF 0x13`) are re-read every five minutes, so a zone
renamed on the console can take that long to show up. System information and
the console temperature come from the undocumented extended message
`0xFF 0xF0` used by the official app.

Between polls the console sends changes of its temperature (`0x2B`,
undocumented) and, according to the documentation, of its zones. It sends the
group status twice after each control command: once as the reply and once as a
change notification. Replies go to every connected client, not only to the one
that asked.

The messages are described in Polyaire's *ZoneTouch 3 Communication Protocol
V1.0* document. Real firmware differs from it in places; those differences
are noted in `custom_components/zonetouch3/zonetouch3.py`.

## Development

```sh
pip install -r requirements_test.txt
pytest
```

This needs the Python version of the Home Assistant release named in
`requirements_test.txt`. The protocol tests in `tests/test_protocol.py` only
need `pytest`; the tests of the Home Assistant side are skipped when Home
Assistant is not installed.
