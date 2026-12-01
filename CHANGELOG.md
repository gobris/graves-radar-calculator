# Changelog

## Unreleased

### Implemented

- Added a horizontal scrollbar to the satellite results table so all columns are reachable on smaller screens.

- Set the default audio analysis band to 200–2000 Hz for new configurations. Existing saved audio limits are preserved.

- Fit the initial window to the display and add vertical scrolling to the settings and status panel.
- Pause waterfall rendering during native Windows move and resize operations, including queued draws.

- Added separate next ISS local pass and GRAVES echo windows with UTC times, countdown, and peak elevation.

- Added optional Space-Track password storage in the operating system credential vault and a color-coded sign-in button.
- Reduced UI stalls by deferring plot and table refresh during window movement, debouncing canvas resizing, and removing blocking worker waits and cross-thread Tk calls.

- Translated the UI, messages, launcher, and documentation into English.
- Skip scoring candidates with masked Doppler samples at each time shift. Synthetic self-test passed and the normal candidate benchmark with zone filtering improved from 10.04 ms to 5.33 ms per match.

### Planned

- **Antenna beam filter for predictions.** Add an optional waterfall filter using the configured receiver antenna pattern, with a relative gain cutoff of −6 dB as the starting value. Draw only the portions of predicted tracks that meet the cutoff and omit tracks that never enter the beam. Apply the filter only to predicted curves and labels so echo detection and catalog matching still consider signals received through sidelobes. Support separate horizontal and vertical beamwidths when available.

- **Prediction overlay.** Verify the existing visibility toggle and display limit during replay, independently of echo matching.
- **Faster identification of short echoes.** Investigate why pings absent from the five displayed predictions sometimes take a long time to identify or remain unmatched. Compare the same WAV recording with predictions hidden and with different display limits. Measure detection-to-identification latency, inspect geometry filtering and matching thresholds, and preserve confidence labels for short or ambiguous echoes.

## 2026-11-30 — Receiver compatibility and initial import

- Documented general VHF SSB receiver support, audio inputs, and factors affecting echo detection.
- Added the application, setup guide, dependencies, and Windows launcher.
- Added a bounded incremental SGP4 Doppler cache for repeated matching of live tracks. It retains up to eight grids and 64 MiB of curve arrays and is cleared when the catalog or station geometry changes.
