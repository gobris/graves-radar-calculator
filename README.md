# GRAVES Satellite Echo Identifier

## Download

| Platform | Download | Start |
|---|---|---|
| **Windows** | **[Download ZIP](https://github.com/gobris/graves-radar-calculator/archive/refs/heads/main.zip)** | Double-click `baslat.bat` |
| **Linux / macOS** | **[Download tar.gz](https://github.com/gobris/graves-radar-calculator/archive/refs/heads/main.tar.gz)** | Run `./run.sh` |

Both downloads always contain the latest version from the `main` branch. They extract to a folder named `graves-radar-calculator-main`.

### Windows

Install Python 3.10 or later from python.org with **tcl/tk** and **Add python.exe to PATH** enabled. Extract the ZIP and double-click `baslat.bat`. It installs the dependencies and starts the app.

### Linux

Install Tk, venv support and PortAudio, then download and start the app:

```bash
sudo apt install python3-tk python3-venv libportaudio2   # Debian/Ubuntu
curl -L https://github.com/gobris/graves-radar-calculator/archive/refs/heads/main.tar.gz | tar xz
cd graves-radar-calculator-main
./run.sh
```

Alternatively use `git clone https://github.com/gobris/graves-radar-calculator.git` and run `./run.sh` in the cloned folder, which makes updating easy with `git pull`. `run.sh` creates a virtual environment in `.venv` on the first run, installs the dependencies and starts the app. On Fedora install `python3-tkinter portaudio`, on Arch `tk portaudio`. Your user needs access to the sound device, usually through the `audio` group. Rotator ports are typically `/dev/ttyUSB0` or `/dev/ttyACM0` and need membership in the `dialout` group. Settings, TLE cache, recordings and results are stored under `~/.config/GravesSatID/`.

[Browse the source code](https://github.com/gobris/graves-radar-calculator/tree/main)

## Receiver setup

Synchronize the computer clock before receiving. Accurate UTC timestamps matter for Doppler matching.

- Select USB and enter the receiver's dial frequency in the application. At **143.049 MHz USB**, the nominal GRAVES carrier corresponds to **1000 Hz** audio at zero Doppler.
- The default software analysis band is **200–2000 Hz**. At 143.049 MHz USB this covers nominal Doppler offsets from **−800 to +1000 Hz**. Widen the software band and receiver passband when you want to capture echoes outside that range.
- Use a wide SSB filter. On the IC-705, FIL1 at about 3.6 kHz is one example. Turn noise blanking and noise reduction off and use slow AGC or disable it.
- Choose the receiver's audio input. **Audio host API** limits the list to one driver interface so each input appears once. On Windows, MME or WASAPI at 48000 Hz is a starting point. On Linux, use ALSA (for example `USB Audio CODEC`) or PulseAudio/PipeWire. Select **All** to list every interface.

## Detection and matching

The app estimates a noise floor separately for each frequency bin. It spends roughly five seconds learning the initial floor, masks persistent carriers and regions outside the passband, and skips frames with broadband impulses. It groups the remaining detections into tracks.

The **Show predicted Doppler curves** option and **Prediction overlay count** control the waterfall overlay. The matcher uses its own catalog candidates and geometry filters. A track can match an object whose prediction is absent from the overlay.

| Status | Meaning |
|---|---|
| MATCHED | A long track has a clear leading candidate. |
| AMBIGUOUS | Multiple candidates fit a long track without a clear winner. |
| UNKNOWN | The matcher found no acceptable candidate. |
| POSSIBLE | A short ping has one strong candidate. |
| SHORT | A short ping has no confident identification. Enable short pings to show them in the results table. |
| PARALLEL | A track follows another track with a nearly constant frequency separation. |
| FRAGMENT | A short track is linked to a match from the same pass. |
| MOON / METEOR | A lunar echo, or a short burst with a nearly constant Doppler that may be a meteor. |
| PING | A short echo whose Doppler sweeps like a satellite but is too brief to confirm a track. |

## Key settings

| Setting | Purpose |
|---|---|
| Locator and station altitude | Receiver position for the bistatic calculation. |
| Measured error at 10 MHz | Enter X if the receiver reads 10 MHz while the actual frequency is 10 MHz + X. The app scales the correction to the tuned frequency. |
| Antenna azimuth, elevation, beamwidth and front-to-back ratio | Describe the antenna direction and relative pattern used in candidate ranking and prediction display. A fixed peak gain in dBi would shift all candidates by the same amount for a given antenna and cancel in relative ISS calibration. |
| Max TLE time shift | Allows a small time shift to account for orbital prediction errors. |
| GRAVES carrier offsets | Defaults to 0 Hz. Add a measured parallel-track offset when appropriate, for example `0, -45`. |
| Restrict matching to the GRAVES scan zone | Applies an illumination geometry filter. |
| Rotor COM | Optionally polls azimuth from a K3NG or GS-232 compatible rotator. |
| Space-Track | Optionally expands the catalog to include additional objects such as debris. Use the Space-Track button to sign in and refresh the catalog. |

The app learns the residual receiver frequency offset from several clear long matches. Use **Reset learned offset** after changing the frequency reference.

## Space-Track sign-in

Enter your username and password, optionally enable **Remember Space-Track password**, then click the Space-Track button. Green means the latest sign-in and any required catalog download succeeded. Red means the app has no confirmed connection. Amber means a check is in progress.

Remembered passwords use the operating system's credential store (Windows Credential Manager on Windows). The app tries saved credentials at startup. Clear the checkbox to remove the saved password. The password is kept out of the JSON settings and logs.

## ISS pass predictions

- **ISS local pass** shows when the ISS is above the receiver's geometric horizon.
- **ISS GRAVES echo window** shows when the ISS is both above that horizon and inside the nominal GRAVES scan sector (90–270° azimuth, 15–40° elevation at the radar). It can fall in a different pass and indicates favorable geometry for an echo.

Both lines show the next or current window independently, with UTC start and end, a countdown or in-progress status, and peak receiver elevation within that window. Predictions use the catalog's ISS TLE, a 48-hour search and a five-second time grid. The display follows live UTC even during WAV replay.

## Recording, replay and calibration

**Record audio to WAV** saves the raw audio alongside JSON with the start time and receiver tuning. **Play WAV** reprocesses the recording using that metadata. Keep the JSON beside the WAV for accurate matching.

The app can calibrate a rough radar cross section estimate from clear ISS matches. Treat it as an order-of-magnitude estimate because beam scanning and changing object orientation affect the return.

On Windows, configuration, cached TLE data, WAV recordings and CSV results are stored under `%APPDATA%\GravesSatID\`. On Linux the same files are stored under `~/.config/GravesSatID/` (or `$XDG_CONFIG_HOME/GravesSatID/`). These files are outside the program folder, so extracting a newer ZIP or tar.gz keeps your settings. A saved Space-Track password is kept in Windows Credential Manager (or the system keyring) and never in `config.json`; the password field stays empty and the panel shows **Password saved** instead.

## Self-test

Run `python graves_sat_id.py --selftest` to exercise detection, matching, and WAV recording and replay with synthetic data. No sound card or internet access is required for the test.

## Meteor echoes and station geometry

Meteors burn up at roughly 85–110 km, much lower than satellites. A meteor echo needs a point at that height that is above the horizon for both GRAVES and the receiver, and ideally inside the GRAVES beam at 15–40° elevation. The status panel shows the best common elevation at 100 km for your station. In central and western Europe it is tens of degrees, so meteor counts are meaningful. From farther away, for example central Türkiye about 2300 km from GRAVES, the common view is only at the horizon, far below the GRAVES beam, and the app warns that GRAVES meteor echoes are unlikely. Short echoes there are usually satellite pings near the zero-Doppler crossing, which the app counts separately as **PING**.
