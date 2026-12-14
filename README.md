# FPVGate RotorHazard Plugin

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/LouisHitchcock/FPVGate/main/images/logo/WhiteLogo.png">
  <img src="https://raw.githubusercontent.com/LouisHitchcock/FPVGate/main/images/logo/BlackLogo.png" width="80" alt="FPVGate">
</picture>

[![Latest release](https://img.shields.io/github/v/release/LouisHitchcock/fpvgate-rh-plugin?label=release&color=009688)](https://github.com/LouisHitchcock/fpvgate-rh-plugin/releases/latest)
[![RotorHazard 4.4+](https://img.shields.io/badge/RotorHazard-4.4%2B-2ea44f)](https://github.com/RotorHazard/RotorHazard)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-lightgrey)](LICENSE)
[![Discord](https://img.shields.io/badge/Discord-join-5865F2?logo=discord&logoColor=white)](https://discord.gg/XwammuWCCj)

**[Website](https://fpvgate.xyz)** ·
**[FPVGate](https://github.com/LouisHitchcock/FPVGate)** ·
**[FPVGate C5MK](https://github.com/LouisHitchcock/FPVGateC5MK)** ·
**[Web flasher](https://fpvgate.xyz/flasher.html)** ·
**[Integration guide](https://github.com/LouisHitchcock/FPVGate/blob/main/docs/ROTORHAZARD_INTEGRATION.md)**

Use an FPVGate as network-connected timing hardware in RotorHazard. The plugin
adds one timing node for an RX5808 gate or up to eight for an ESP32-C5 gate.
RotorHazard runs your heats and records your results. The gate supplies live
RSSI and passes with its own timestamps.

## Quick navigation

| I want to… | Go to |
|---|---|
| Connect an FPVGate to RotorHazard | [Installation](#installation) and [setup](#setup) |
| Plug an ESP32-C5 directly into RotorHazard over USB | [C5MK USB guide](https://github.com/LouisHitchcock/FPVGateC5MK/blob/main/docs/USB_ROTORHAZARD.md) |
| Tune receivers or mirror a race on the gate | [Gate settings](#gate-settings) |
| Add timing points around the course | [Split times](#split-times) |
| Check versions or recover a connection | [Compatibility](#compatibility) and [troubleshooting](#troubleshooting) |

## Choose your connection

| Hardware | Connection to RotorHazard | Timing nodes |
|---|---|---|
| FPVGate with RX5808, including Novacore AIO | This plugin over a network connection to the gate | 1 per gate |
| FPVGate with ESP32-C5, including C5MK AIO | This plugin over a network connection to the gate | Up to 8 per gate |
| ESP32-C5 running FPVGate C5MK directly | Native RotorHazard serial nodes over USB | Up to 8 on one USB port |

## What it does

- **Gate-timestamped passes.** The plugin converts gate timestamps to
  RotorHazard's clock, so laps use the time of the pass at the gate.
- **Live RSSI and tuning.** See each node's signal and crossing indicator,
  change frequency and EnterAt/ExitAt in RotorHazard, and review recorded RSSI in Marshal.
- **Race mirroring.** Have the gate's display, LEDs and speaker follow the
  RotorHazard race when those outputs are available.
- **Reconnect and replay.** Plugin v2.3.2 reconnects after a gate reboot.
  With replay-capable firmware, the plugin can recover up to 64 passes after
  a connection drops. Recovered passes keep their original timestamps. A
  gate reboot clears the previous boot's buffer.

## Installation

1. Download the plugin ZIP from the [latest release](https://github.com/LouisHitchcock/fpvgate-rh-plugin/releases/latest).
2. Stop RotorHazard. Extract the ZIP and copy `custom_plugins/fpvgate/` into
   the `plugins/` directory under your RotorHazard data folder. A typical
   install ends up at `~/rh-data/plugins/fpvgate/__init__.py`. For an
   upgrade, replace the existing `fpvgate` directory.
3. Start RotorHazard.

## Setup

1. Make sure the RotorHazard server can reach the gate over Wi-Fi, Ethernet
   or USB networking. [FPVGate networking guide](https://github.com/LouisHitchcock/FPVGate/blob/main/docs/NETWORKING.md)
2. In RotorHazard, open **Settings > FPVGate** and save the gate's IP address
   or hostname in **FPVGate Address**. Restart RotorHazard to add the gate's nodes.
3. Check that the **FPVGate** panel shows **Connected**, then open
   **Settings > Sensor Tuning** to check live RSSI.

On the first connection, RotorHazard adopts the gate's frequencies and
thresholds into the current profile. It sends subsequent changes to the
gate. ESP32-C5 receivers tune 5180 to 5917 MHz. The plugin logs a warning
and switches off a node set outside that range.

### Gate settings

| Setting | What it does |
|---|---|
| **Nodes** | Sets a fallback node count when the gate is unreachable at startup. |
| **Run races on the gate too** | Mirrors race start, stop and clear on the gate. Enabled by default. |
| **Full-resolution RSSI** | Uses the C5's 0–1023 scale instead of 0–255 with firmware that reports `rawMax`. Thresholds use the same scale and snap to steps of four. Restart RotorHazard after changing this option. |
| **LED Gate Address** | Optional address of an FPVGate LED Controller to show race starts, finishes and laps. |

## Compatibility

| Feature | Requirement |
|---|---|
| Lap timing and receiver nodes | RotorHazard 4.4.0 or later and FPVGate firmware [v1.9.0-Multi-Alpha-2](https://github.com/LouisHitchcock/FPVGate/releases/tag/v1.9.0-Multi-Alpha-2) or later for the hardware interface. |
| Pass replay | Plugin v2.3.2 and gate firmware that reports `"passSeq": true` from `/api/rh/info`. |
| Split timing | RotorHazard with the plugin split timer API, RHAPI 1.10. |
| Split gate tuning inside RotorHazard | RotorHazard with the proposed `register_sensor_tuning` API, RHAPI 1.11. |

Pass replay was bench-tested with injected passes on a Waveshare S3-ETH and
ESP32-C5 receiver using RotorHazard 4.5.2 and 4.6.0-dev.3. Physical
eight-pilot race testing is still outstanding. [Plugin release notes](RELEASE_NOTES.md)

## Split times

Additional FPVGates can record split times on RotorHazard's Race page and
save them with the race.

1. Set up the start/finish gate first. In **Settings > FPVGate**, enter the
   first split gate's address in **Split Gate 1**. Use **Add Split Gate** for
   any other gates in course order, then restart RotorHazard.
2. Split gate slots follow the corresponding finish gate frequencies.
   Set each gate's own thresholds in **Settings > Sensor Tuning** if your
   RotorHazard build supports RHAPI 1.11, or configure them on the gate.
3. Optionally enter **Split Distance** in metres from the previous timing
   point for speed, and select **Split Callouts**. If RotorHazard secondary
   timers provide the first splits, set **First Split Number** to the next
   number.
4. Use **Remove Split Gate** and restart RotorHazard to remove a gate.

In Sensor Tuning, **Capture** uses three seconds of receiver samples and
keeps EnterAt at least five RSSI units below a known peak. A disconnect
cancels capture. RotorHazard applies its usual split order and requires an
assigned pilot in the seat. A single-node RX5808 split gate serves the first
seat.

## Troubleshooting

| Symptom | Check |
|---|---|
| The panel says **Not connected** | Open `http://<gate>/api/rh/info` from the machine running RotorHazard. Check routing to the gate, including from inside any VM or container. |
| No FPVGate nodes appear | Save **FPVGate Address**, restart RotorHazard and check that only one copy of the plugin is installed. |
| Passes are missing after a disconnect | Look for `"passSeq": true` in `/api/rh/info`. The RotorHazard log reports replayed passes and passes that fell out of the buffer. |

## How it works

The plugin polls the gate clock, sets node frequencies and thresholds over
HTTP, and listens for `rhPass` and `rhRssi` over server-sent events. It uses
the clock sample with the shortest recent round trip and applies clock
corrections between crossings. RotorHazard stores RSSI history for Marshal.
[HTTP endpoints and replay format](https://github.com/LouisHitchcock/FPVGate/blob/main/docs/ROTORHAZARD_INTEGRATION.md#how-it-works)

## Version 1 firmware

Legacy firmware can still post laps to `/fpvgate/lap` and synchronise
through `/fpvgate/time`. On those gates, set Race Synchronization to
**RotorHazard** and enter the server's IP address and the pilot's seat.
This mode supplies one seat.

## Licence

MIT. [Licence text](LICENSE)
