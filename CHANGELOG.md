# Changelog

## Unreleased

- Settings survive updates and unplugged radios: an audio input or host API that is missing at startup no longer overwrites the saved choice, and the first start of a new version keeps a copy of the previous settings as `config.backup-<version>.json`.
- The Space-Track panel shows whether a password is saved in the system credential store, and the log reports whether it was found at startup. The password field stays empty by design; the password is never written to `config.json`.

## 1.3 — 2026-12-14

- Slope-aware tracking: until a new track has a measured Doppler rate, its gate allows up to 60 Hz/s. Short GRAVES pings near the zero-Doppler crossing often sweep 20–50 Hz/s; they were previously split into 2–5 point fragments and counted as meteors.
- Short unconfirmed echoes that sweep faster than 8 Hz/s are now counted as **PING** (a satellite ping too brief to confirm) instead of **METEOR**. Meteors are reserved for flat, short bursts.
- Added a meteor geometry check: the app computes the best common elevation of a 100 km point seen from both GRAVES and the receiver, and warns when GRAVES meteor echoes are unlikely at the station.
- Recorded audio, 297 s on 2026-12-14 from KM69hu, same settings, no TLE catalog: confirmed satellite tracks 6 → 10 (all six earlier tracks unchanged, four steep pings recovered), meteor count 6 → 1, short pings 1, DSP and tracking time 0.6 s in both versions. Synthetic self-test passes; on a synthetic 8000-object catalog there were no wrong labels before or after.
- Quieter launchers: `baslat.bat` and `run.sh` no longer show pip's version notice or the "script is not on PATH" warning, and install dependencies quietly.
- `baslat.bat` stops with a clear message if dependency installation fails, and only keeps the window open when the app exits with an error.

## 1.2 — 2026-12-01

- Added Linux support: `run.sh` launcher with a local virtual environment, platform file manager for **Open log folder**, a platform monospace font, `~/.config/GravesSatID/` (honouring `XDG_CONFIG_HOME`) for data, and Linux-specific audio and rotator hints.
- Added an **Audio host API** selector. The input list defaults to MME on Windows, ALSA on Linux and Core Audio on macOS, so each device appears once. **All** lists every interface. The choice is stored as the new `hostapi` configuration key.
- Translated the remaining `σ-indeks` label in track details.
- Added `.gitignore` for virtual environments, caches and WAV recordings.
- Windows ZIP and Linux tar.gz downloads now come directly from `main`. The separate `download` branch was removed.

## 1.1 — 2026-12-01

- Added an optional −6 dB antenna beam filter for predicted curves and labels, with separate horizontal and vertical overlay beamwidths.
- Kept horizontal and vertical scrolling for the detected-satellite table and added a vertical scrollbar to its Details tab.

### Earlier changes in this release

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


- **Prediction overlay.** Verify the existing visibility toggle and display limit during replay, independently of echo matching.
- **Faster identification of short echoes.** Investigate why pings absent from the five displayed predictions sometimes take a long time to identify or remain unmatched. Compare the same WAV recording with predictions hidden and with different display limits. Measure detection-to-identification latency, inspect geometry filtering and matching thresholds, and preserve confidence labels for short or ambiguous echoes.

## 2026-11-30 — Receiver compatibility and initial import

- Documented general VHF SSB receiver support, audio inputs, and factors affecting echo detection.
- Added the application, setup guide, dependencies, and Windows launcher.
- Added a bounded incremental SGP4 Doppler cache for repeated matching of live tracks. It retains up to eight grids and 64 MiB of curve arrays and is cleared when the catalog or station geometry changes.
