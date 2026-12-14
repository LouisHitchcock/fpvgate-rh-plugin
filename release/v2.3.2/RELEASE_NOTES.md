# FPVGate RotorHazard Plugin v2.3.2

- Reconnects the timing stream promptly after the plugin detects a gate restart.
- Recovers buffered passes after a network interruption when the gate firmware
  advertises `passSeq` in `/api/rh/info`. The gate retains its latest 64 passes
  in memory. Replayed passes retain their original timestamps and are
  delivered once. A reboot clears the previous boot's buffer.
- Includes the timing corrections from the prerelease. RSSI history uses the
  gate's peak sample times, and the plugin applies clock corrections between
  crossings so live timing and Marshal use the same clock mapping.

Normal lap timing supports RotorHazard 4.4.0 and later. Split timing and Sensor
Tuning require the corresponding RotorHazard APIs. Existing compatible gate
firmware can use the reconnect fix. Replay requires a firmware build with the
RotorHazard pass buffer. The Waveshare bench build used [FPVGate commit b69631b6](https://git.louishitchcock.xyz/louis/FPVGate/commit/b69631b64ccc06790912996a58d2d0366ff1c8ed).

## Install

1. Back up the RotorHazard database and stop RotorHazard.
2. Extract `fpvgate-rh-plugin-v2.3.2.zip` and copy `custom_plugins/fpvgate/`
   into the RotorHazard data directory's `plugins/` folder. Replace the
   existing FPVGate plugin directory if upgrading.
3. Restart RotorHazard. Check that the FPVGate panel shows Connected and the
   startup log reports `FPVGate plugin 2.3.2`.

The release includes a SHA-256 checksum for the ZIP.
