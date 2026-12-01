# GRAVES development guide

The app extracts Doppler tracks from VHF receiver audio and identifies candidate objects with bistatic SGP4 predictions. Keep the interface, logs, README and changelog in English. IC-705 is one receiver example. Any suitable VHF SSB receiver with a computer audio connection is supported.

- Read the current branch and changelog before editing. Preserve other contributors' changes and keep commits focused.
- Preserve Doppler sign, UTC timestamps, ECEF conventions, SGP4/WGS-72 and match thresholds unless the change explicitly calls for a different model.
- Keep prediction overlays independent of candidate matching. Preserve configuration keys and WAV metadata compatibility.
- For performance changes, compare the same data and settings before and after. Report match status, candidate order and runtime. Include catalog size and distinguish synthetic from recorded audio.
- Keep caches bounded and invalidate them when their inputs change. Never commit Space-Track passwords, credentials, or private recordings.
- Run the synthetic self-test with `python graves_sat_id.py --selftest` when changing DSP, matching or replay, and record meaningful changes in `CHANGELOG.md`.

Use Python 3.10 or later. Run `python graves_sat_id.py` to start the UI, `baslat.bat` on Windows or `./run.sh` on Linux. Keep both platforms working: use the platform helpers (`IS_WIN`, `open_folder`, `MONO_FONT`) instead of Windows-only calls. See the README for receiver setup.
