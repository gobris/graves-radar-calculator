#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GRAVES Satellite Echo Identifier  (graves_sat_id.py)
=================================================

Detects GRAVES (143.050 MHz) echoes in VHF receiver audio, extracts Doppler
tracks from the waterfall, and compares them with bistatic predictions from a
TLE catalog. It lists candidate matches and labels unmatched tracks UNKNOWN.

Usage:
    python graves_sat_id.py              -> Interface (Windows / Linux)
    python graves_sat_id.py --selftest   -> Synthetic test (no sound card required)

Required packages: numpy sgp4 matplotlib sounddevice requests
Optional:     skyfield (lunar Doppler line), pyserial (K3NG/GS-232 rotator polling)
"""

import argparse
import csv
import json
import math
import os
import queue
import re
import sys
import threading
import time
import traceback
import warnings
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from sgp4.api import Satrec, SatrecArray, WGS72

warnings.filterwarnings("ignore", category=RuntimeWarning)

VERSION = "1.3"
APP_TITLE = f"GRAVES Satellite Echo Identifier v{VERSION}"

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
if IS_WIN:
    APP_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "GravesSatID"
else:
    APP_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")) / "GravesSatID"
MONO_FONT = ("Consolas", 9) if IS_WIN else (("Menlo", 10) if IS_MAC else ("DejaVu Sans Mono", 9))
# Default audio host API, so each physical input is listed once.
DEFAULT_HOSTAPI = "MME" if IS_WIN else ("Core Audio" if IS_MAC else "ALSA")
ALL_HOSTAPIS = "All"


def open_folder(path):
    """Open a folder in the platform file manager."""
    import subprocess
    path = str(path)
    if IS_WIN:
        os.startfile(path)
    elif IS_MAC:
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])
TLE_DIR = APP_DIR / "tle"
LOG_DIR = APP_DIR / "logs"
CONFIG_PATH = APP_DIR / "config.json"

# --------------------------------------------------------------------------
# Fiziksel sabitler ve GRAVES verici bilgisi
# --------------------------------------------------------------------------
F0_HZ = 143_050_000.0
C_KMS = 299_792.458
LAMBDA_M = 299_792_458.0 / F0_HZ
OMEGA_E = 7.292115146706979e-5          # rad/s
R_EARTH = 6378.137                       # km

GRAVES_LAT, GRAVES_LON, GRAVES_H_KM = 47.3480, 5.5151, 0.20   # Broye-les-Pesmes (JN27si)
GRAVES_AZ = (90.0, 270.0)
GRAVES_EL = (15.0, 40.0)
METEOR_HEIGHT_KM = 100.0
# Below this common elevation at meteor height, a station can only see meteors at grazing angles
# far under the GRAVES beam, so meteor echoes are rare.
METEOR_MIN_COMMON_EL_DEG = 3.0

CELESTRAK_GROUPS = [
    "active", "stations", "visual", "analyst", "last-30-days",
    "cosmos-1408-debris", "fengyun-1c-debris",
    "iridium-33-debris", "cosmos-2251-debris",
]
CELESTRAK_URL = "https://celestrak.org/NORAD/elements/gp.php?GROUP={g}&FORMAT=tle"
SATCAT_URL = "https://celestrak.org/pub/satcat.csv"
ST_LOGIN = "https://www.space-track.org/ajaxauth/login"
ST_QUERY = ("https://www.space-track.org/basicspacedata/query/class/gp/"
            "decay_date/null-val/epoch/%3Enow-30/orderby/norad_cat_id/format/json")

RCS_SIZE_M2 = {"SMALL": 0.05, "MEDIUM": 0.5, "LARGE": 5.0}
KNOWN_RCS = {25544: 400.0}               # ISS (kaba), katalogda yoksa
CALIB_IDS = (25544,)

TRACK_GAP_S = 20.0
LONG_SPAN_S = 8.0
LONG_MIN_PTS = 16
FRAME_HOP_S = 0.25

DEFAULTS = {
    "device": "",
    "hostapi": DEFAULT_HOSTAPI,
    "samplerate": 48000,
    "dial_mhz": 143.0485,
    "mode": "USB",
    "ref_err_10mhz_hz": 0.0,
    "locator": "KM69",
    "rx_alt_m": 900.0,
    "ant_az": 300.0,
    "ant_el": 5.0,
    "ant_bw": 40.0,
    "ant_fb_db": 15.0,
    "audio_lo": 200.0,
    "audio_hi": 2000.0,
    "snr_thr_db": 9.0,
    "rms_thr_hz": 8.0,
    "max_offset_hz": 10.0,
    "max_dt_s": 2.0,
    "zone_only": True,
    "learned_offset": None,
    "show_pings": False,
    "record_wav": False,
    "replay_speed": "4",
    "carriers": "0",
    "waterfall_s": 180.0,
    "show_pred": True,
    "pred_beam_filter": False,
    "pred_beam_h": 0.0,
    "pred_beam_v": 0.0,
    "pred_n": 20,
    "spacetrack_user": "",
    "rotator_port": "",
    "rotator_baud": 9600,
    "calib_K": None,
    "tle_max_age_h": 12.0,
    "cfg_ver": 2,
}


def backup_config_on_upgrade(saved):
    """Keep a copy of the settings written by a different app version before they are rewritten."""
    old = str(saved.get("app_version", "unknown"))
    if old == VERSION:
        return
    try:
        dst = CONFIG_PATH.with_name(f"config.backup-{re.sub(r'[^0-9A-Za-z._-]', '_', old)}.json")
        if not dst.exists():
            dst.write_text(CONFIG_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    except Exception:
        pass


def load_config():
    cfg = dict(DEFAULTS)
    try:
        if CONFIG_PATH.exists():
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            backup_config_on_upgrade(saved)
            if int(saved.get("cfg_ver", 1)) < 2:
                for k in ("snr_thr_db", "rms_thr_hz", "max_offset_hz", "max_dt_s"):
                    saved.pop(k, None)
                saved["cfg_ver"] = 2
            cfg.update(saved)
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        c = {k: v for k, v in cfg.items() if k != "spacetrack_pass"}
        c["app_version"] = VERSION
        CONFIG_PATH.write_text(json.dumps(c, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def parse_carriers(s):
    out = []
    for p in re.split(r"[,; ]+", str(s).strip()):
        if p:
            try:
                out.append(float(p))
            except ValueError:
                pass
    return out or [0.0]


def utc_str(t, fmt="%H:%M:%S"):
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime(fmt)


# --------------------------------------------------------------------------
# Locator ve jeodezi
# --------------------------------------------------------------------------
def locator_to_latlon(loc):
    s = loc.strip().upper()
    if len(s) < 4 or len(s) % 2:
        raise ValueError("Locator must have 4, 6, 8, or 10 characters")
    if not ("A" <= s[0] <= "R" and "A" <= s[1] <= "R" and s[2].isdigit() and s[3].isdigit()):
        raise ValueError("Invalid locator")
    lon = (ord(s[0]) - 65) * 20.0 - 180.0 + int(s[2]) * 2.0
    lat = (ord(s[1]) - 65) * 10.0 - 90.0 + int(s[3]) * 1.0
    dlon, dlat = 2.0, 1.0
    i = 4
    while i < len(s):
        a, b = s[i], s[i + 1]
        if (i // 2) % 2 == 0:
            if not ("A" <= a <= "X" and "A" <= b <= "X"):
                raise ValueError("Invalid locator")
            dlon /= 24.0
            dlat /= 24.0
            lon += (ord(a) - 65) * dlon
            lat += (ord(b) - 65) * dlat
        else:
            if not (a.isdigit() and b.isdigit()):
                raise ValueError("Invalid locator")
            dlon /= 10.0
            dlat /= 10.0
            lon += int(a) * dlon
            lat += int(b) * dlat
        i += 2
    return lat + dlat / 2.0, lon + dlon / 2.0


def geodetic_to_ecef(lat, lon, h_km):
    a = 6378.137
    f = 1.0 / 298.257223563
    e2 = f * (2 - f)
    phi, lam = math.radians(lat), math.radians(lon)
    n = a / math.sqrt(1 - e2 * math.sin(phi) ** 2)
    return np.array([(n + h_km) * math.cos(phi) * math.cos(lam),
                     (n + h_km) * math.cos(phi) * math.sin(lam),
                     (n * (1 - e2) + h_km) * math.sin(phi)])


def enu_matrix(lat, lon):
    phi, lam = math.radians(lat), math.radians(lon)
    sp, cp, sl, cl = math.sin(phi), math.cos(phi), math.sin(lam), math.cos(lam)
    return np.array([[-sl, cl, 0.0],
                     [-sp * cl, -sp * sl, cp],
                     [cp * cl, cp * sl, sp]])


class Geometry:
    def __init__(self, rx_lat, rx_lon, rx_h_km):
        self.rx_lat, self.rx_lon, self.rx_h_km = rx_lat, rx_lon, rx_h_km
        self.tx = geodetic_to_ecef(GRAVES_LAT, GRAVES_LON, GRAVES_H_KM)
        self.Mtx = enu_matrix(GRAVES_LAT, GRAVES_LON)
        self.rx = geodetic_to_ecef(rx_lat, rx_lon, rx_h_km)
        self.Mrx = enu_matrix(rx_lat, rx_lon)


def az_el(r, st, m):
    d = r - st
    enu = d @ m.T
    rng = np.linalg.norm(d, axis=-1)
    az = np.degrees(np.arctan2(enu[..., 0], enu[..., 1])) % 360.0
    el = np.degrees(np.arcsin(np.clip(enu[..., 2] / np.maximum(rng, 1e-9), -1, 1)))
    return az, el, rng


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
def unix_to_jdfr(t):
    t = np.ascontiguousarray(np.asarray(t, dtype=np.float64))
    days = np.floor(t / 86400.0)
    return 2440587.5 + days, (t - days * 86400.0) / 86400.0


def gmst(jd):
    tut1 = (jd - 2451545.0) / 36525.0
    temp = (-6.2e-6 * tut1 ** 3 + 0.093104 * tut1 ** 2
            + (876600.0 * 3600.0 + 8640184.812866) * tut1 + 67310.54841)
    return np.mod(np.radians(temp / 240.0), 2 * np.pi)


def propagate(sa, t_unix):
    """Propagate at Unix times. Return ECEF position, velocity, and validity."""
    jd, fr = unix_to_jdfr(t_unix)
    e, r, v = sa.sgp4(jd, fr)
    th = gmst(jd + fr)
    c, s = np.cos(th), np.sin(th)
    x, y, z = r[..., 0], r[..., 1], r[..., 2]
    xe = c * x + s * y
    ye = -s * x + c * y
    vx = c * v[..., 0] + s * v[..., 1] + OMEGA_E * ye
    vy = -s * v[..., 0] + c * v[..., 1] - OMEGA_E * xe
    re_ = np.stack([xe, ye, z], axis=-1)
    ve_ = np.stack([vx, vy, v[..., 2]], axis=-1)
    ok = (e == 0) & np.all(np.isfinite(r), axis=-1)
    return re_, ve_, ok


def bistatic_doppler(r, v, geo):
    dt_ = r - geo.tx
    rt = np.linalg.norm(dt_, axis=-1)
    rrt = np.sum(dt_ * v, axis=-1) / rt
    dr_ = r - geo.rx
    rr = np.linalg.norm(dr_, axis=-1)
    rrr = np.sum(dr_ * v, axis=-1) / rr
    return -(F0_HZ / C_KMS) * (rrt + rrr), rt, rr


def ant_gain_db(az, el, ant_az, ant_el, bw, fb):
    az, el = np.radians(az), np.radians(el)
    u = np.stack([np.cos(el) * np.sin(az), np.cos(el) * np.cos(az), np.sin(el)], axis=-1)
    a0, e0 = math.radians(ant_az), math.radians(ant_el)
    b = np.array([math.cos(e0) * math.sin(a0), math.cos(e0) * math.cos(a0), math.sin(e0)])
    ang = np.degrees(np.arccos(np.clip(u @ b, -1, 1)))
    main = -12.0 * (ang / max(bw, 1.0)) ** 2
    floor = np.where(ang > 90.0, -abs(fb), -20.0)
    return np.maximum(main, floor), ang


def graves_zone(az_t, el_t):
    daz = np.maximum(0, np.maximum(GRAVES_AZ[0] - az_t, az_t - GRAVES_AZ[1]))
    de = np.maximum(0, np.maximum(GRAVES_EL[0] - el_t, el_t - GRAVES_EL[1]))
    return np.minimum(0.5 * (daz + de), 20.0), (daz == 0) & (de == 0)


def iss_pass_windows(satellite, geo, now):
    """Find independent local and bistatic windows using the nominal scan zone."""
    step = 5.0
    times = now + np.arange(-1200.0, 48 * 3600 + step, step)
    r, _, ok = propagate(satellite, times)
    az_tx, el_tx, _ = az_el(r[0], geo.tx, geo.Mtx)
    _, el_rx, _ = az_el(r[0], geo.rx, geo.Mrx)
    _, in_zone = graves_zone(az_tx, el_tx)
    visible = ok[0] & (el_rx > 0.0)

    def first(mask):
        edges = np.flatnonzero(np.diff(np.r_[False, mask, False]))
        for start, stop in edges.reshape(-1, 2):
            last = stop - 1
            if times[last] + step <= now:
                continue
            return (float(times[start]), float(times[last] + step),
                    float(np.max(el_rx[start:stop])))
        return None

    return first(visible), first(visible & in_zone)


def format_iss_window(window, now):
    if window is None:
        return "None predicted in the next 48 h"
    start, end, peak = window
    if end < now:
        return "Updating…"
    utc = "%d %b %H:%M:%S"
    countdown = ("in " + str(int(math.ceil((start - now) / 60))) + " min"
                 if start > now else "in progress")
    return f"{utc_str(start, utc)} – {utc_str(end, utc)} UTC ({countdown}, peak {peak:.0f}°)"


def meteor_common_view(geo, height_km=METEOR_HEIGHT_KM, n=721):
    """Best common elevation (deg) of a point at meteor height seen from both GRAVES and the
    receiver, searched along the great circle between them. Negative means no common view."""
    a = geo.tx / np.linalg.norm(geo.tx)
    b = geo.rx / np.linalg.norm(geo.rx)
    om = math.acos(float(np.clip(a @ b, -1, 1)))
    f = np.linspace(0.0, 1.0, n)[:, None]
    u = (np.sin((1 - f) * om) * a + np.sin(f * om) * b) / math.sin(om)
    p = u * (R_EARTH + height_km)
    _, el_t, _ = az_el(p, geo.tx, geo.Mtx)
    _, el_r, _ = az_el(p, geo.rx, geo.Mrx)
    m = np.minimum(el_t, el_r)
    i = int(np.argmax(m))
    return float(m[i]), float(el_t[i])


def graves_sector(az):
    if GRAVES_AZ[0] <= az <= GRAVES_AZ[1]:
        return int(min((az - 90.0) // 45.0, 3)) + 1
    return 0


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
def parse_tle_text(text):
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    out, i = [], 0
    while i < len(lines):
        if lines[i].startswith("1 ") and i + 1 < len(lines) and lines[i + 1].startswith("2 "):
            out.append((f"NORAD {lines[i][2:7].strip()}", lines[i], lines[i + 1]))
            i += 2
        elif (i + 2 < len(lines) and lines[i + 1].startswith("1 ")
              and lines[i + 2].startswith("2 ")):
            name = lines[i].strip()
            if name.startswith("0 "):
                name = name[2:]
            out.append((name, lines[i + 1], lines[i + 2]))
            i += 3
        else:
            i += 1
    return out


def _fresh(p, hours):
    return p.exists() and (time.time() - p.stat().st_mtime) < hours * 3600.0


def _epoch_key(l1):
    try:
        yy = int(l1[18:20])
        d = float(l1[20:32])
        return (2000 + yy if yy < 57 else 1900 + yy) * 1000.0 + d
    except Exception:
        return 0.0


class Catalog:
    def __init__(self):
        self.names, self.types, self.rcs_src, self.satrecs = [], [], [], []
        self.norad = np.zeros(0, dtype=int)
        self.rcs = np.zeros(0)
        self.sa = None
        self.loaded_at = None
        self.version = 0
        self.lock = threading.RLock()

    def __len__(self):
        return len(self.satrecs)

    # --- indirme ---
    def update(self, force=False, max_age_h=12.0, log=print):
        import requests
        TLE_DIR.mkdir(parents=True, exist_ok=True)
        hdr = {"User-Agent": f"GravesSatID/{VERSION} (amateur radio research)"}
        for g in CELESTRAK_GROUPS:
            p = TLE_DIR / f"{g}.tle"
            if not force and _fresh(p, max_age_h):
                continue
            try:
                r = requests.get(CELESTRAK_URL.format(g=g), headers=hdr, timeout=120)
                r.raise_for_status()
                n = len(parse_tle_text(r.text))
                if n == 0:
                    log(f"CelesTrak '{g}': no data")
                    continue
                p.write_text(r.text, encoding="utf-8")
                log(f"CelesTrak '{g}': {n} objects downloaded")
            except Exception as e:
                log(f"CelesTrak '{g}' download failed: {e}")
        p = TLE_DIR / "satcat.csv"
        if force or not _fresh(p, 24 * 7):
            try:
                r = requests.get(SATCAT_URL, headers=hdr, timeout=300)
                r.raise_for_status()
                p.write_text(r.text, encoding="utf-8")
                log("CelesTrak SATCAT (RCS) downloaded")
            except Exception as e:
                log(f"SATCAT download failed (using estimated RCS): {e}")
    def update_spacetrack(self, user, password, force=False, max_age_h=12.0, log=print):
        import requests

        TLE_DIR.mkdir(parents=True, exist_ok=True)
        path = TLE_DIR / "spacetrack.json"
        headers = {"User-Agent": f"GravesSatID/{VERSION} (amateur radio research)"}
        with requests.Session() as session:
            response = session.post(ST_LOGIN, data={"identity": user, "password": password},
                                    headers=headers, timeout=20)
            response.raise_for_status()
            login = response.json()
            if isinstance(login, dict) and str(login.get("Login", "")).lower() == "failed":
                raise RuntimeError("Space-Track did not confirm the login")
            if force or not _fresh(path, max_age_h):
                response = session.get(ST_QUERY, headers=headers, timeout=120)
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, list) or not data or not all(isinstance(row, dict) for row in data):
                    raise ValueError("Invalid Space-Track catalog")
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data), encoding="utf-8")
                tmp.replace(path)
                log(f"Space-Track: {len(data)} objects downloaded (full catalog)")

    def load(self, log=print):
        recs = {}

        def add(name, l1, l2, rcs_size=None, otype=None):
            try:
                nid = int(l1[2:7])
            except ValueError:
                return
            k = _epoch_key(l1)
            old = recs.get(nid)
            if old is None or k > old["k"]:
                rec = {"name": name, "l1": l1, "l2": l2, "k": k,
                       "rcs_size": rcs_size or (old or {}).get("rcs_size"),
                       "otype": otype or (old or {}).get("otype")}
                recs[nid] = rec
            else:
                if rcs_size and not old.get("rcs_size"):
                    old["rcs_size"] = rcs_size
                if otype and not old.get("otype"):
                    old["otype"] = otype

        if TLE_DIR.exists():
            for p in sorted(TLE_DIR.glob("*.tle")):
                try:
                    for name, l1, l2 in parse_tle_text(p.read_text(encoding="utf-8", errors="ignore")):
                        add(name, l1, l2)
                except Exception as e:
                    log(f"{p.name} could not be read: {e}")
            p = TLE_DIR / "spacetrack.json"
            if p.exists():
                try:
                    for d in json.loads(p.read_text(encoding="utf-8")):
                        l1, l2 = d.get("TLE_LINE1"), d.get("TLE_LINE2")
                        if l1 and l2:
                            nm = (d.get("TLE_LINE0") or d.get("OBJECT_NAME") or "").strip()
                            if nm.startswith("0 "):
                                nm = nm[2:]
                            add(nm or f"NORAD {l1[2:7].strip()}", l1, l2,
                                (d.get("RCS_SIZE") or "").upper() or None, d.get("OBJECT_TYPE"))
                except Exception as e:
                    log(f"spacetrack.json could not be read: {e}")

        satcat = {}
        p = TLE_DIR / "satcat.csv"
        if p.exists():
            try:
                with open(p, encoding="utf-8", errors="ignore") as fh:
                    for row in csv.DictReader(fh):
                        try:
                            nid = int(row.get("NORAD_CAT_ID", "0"))
                        except ValueError:
                            continue
                        rv = row.get("RCS") or ""
                        try:
                            rv = float(rv)
                        except ValueError:
                            rv = None
                        satcat[nid] = (rv, row.get("OBJECT_TYPE") or None)
            except Exception as e:
                log(f"satcat.csv could not be read: {e}")

        names, types, rsrc, sats, norads, rcs = [], [], [], [], [], []
        for nid, rec in sorted(recs.items()):
            try:
                s = Satrec.twoline2rv(rec["l1"], rec["l2"], WGS72)
            except Exception:
                continue
            name = rec["name"]
            sc_rcs, sc_type = satcat.get(nid, (None, None))
            otype = rec.get("otype") or sc_type or ""
            up = name.upper()
            if sc_rcs and sc_rcs > 0:
                val, src = sc_rcs, "SATCAT"
            elif rec.get("rcs_size") in RCS_SIZE_M2:
                val, src = RCS_SIZE_M2[rec["rcs_size"]], f"ST-{rec['rcs_size']}"
            elif nid in KNOWN_RCS:
                val, src = KNOWN_RCS[nid], "fixed"
            elif "R/B" in up or otype.upper() in ("R/B", "ROCKET BODY"):
                val, src = 8.0, "estimate(R/B)"
            elif " DEB" in up or otype.upper() in ("DEB", "DEBRIS"):
                val, src = 0.1, "estimate(DEB)"
            else:
                val, src = 1.0, "estimate"
            names.append(name)
            types.append(otype)
            rsrc.append(src)
            sats.append(s)
            norads.append(nid)
            rcs.append(val)

        self._set(names, types, rsrc, sats, norads, rcs)
        log(f"Catalog loaded: {len(self)} objects" + ("" if sats else " (no new data, keeping existing catalog)"))

    def _set(self, names, types, rsrc, sats, norads, rcs):
        if not sats and self.sa is not None:
            return
        sa = SatrecArray(sats) if sats else None
        with self.lock:
            self._set_locked(names, types, rsrc, sats, norads, rcs, sa)

    def _set_locked(self, names, types, rsrc, sats, norads, rcs, sa):
        self.names, self.types, self.rcs_src, self.satrecs = names, types, rsrc, sats
        self.norad = np.array(norads, dtype=int)
        self.rcs = np.array(rcs, dtype=float)
        self.sa = sa
        self.loaded_at = time.time()
        self.version += 1

    def subset(self, idx):
        return SatrecArray([self.satrecs[i] for i in idx])


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
class Matcher:
    def __init__(self, catalog, geo):
        self.cat = catalog
        self.geo = geo
        self._pf = {}
        self._pf_ver = -1
        self._curve_cache = {}
        self._curve_cache_bytes = 0
        self._curve_cache_ver = -1
        self._curve_cache_limit = 8
        self._curve_cache_max_bytes = 64 * 1024 * 1024

    def reset(self, geo=None):
        if geo is not None:
            self.geo = geo
        self._pf.clear()
        self._curve_cache.clear()
        self._curve_cache_bytes = 0
        self._curve_cache_ver = -1

    def _doppler_grid(self, idx, tg, zone_only):
        """Return cached SGP4 Doppler curves, extending an open track's grid as needed."""
        if self._curve_cache_ver != self.cat.version:
            self._curve_cache.clear()
            self._curve_cache_bytes = 0
            self._curve_cache_ver = self.cat.version

        idx_key = np.ascontiguousarray(idx, dtype=np.int64).tobytes()
        key = (self.cat.version, idx_key, float(tg[0]), bool(zone_only))
        entry = self._curve_cache.pop(key, None)
        if entry is None:
            sa = self.cat.subset(idx)
            nvalid = 0
            capacity = max(16, len(tg))
            fd = np.empty((len(idx), capacity), dtype=np.float64)
        else:
            sa, fd, nvalid = entry
            self._curve_cache_bytes -= fd.nbytes

        if nvalid < len(tg):
            needed = len(tg)
            if needed > fd.shape[1]:
                capacity = max(needed, int(fd.shape[1] * 1.5))
                grown = np.empty((len(idx), capacity), dtype=np.float64)
                if nvalid:
                    grown[:, :nvalid] = fd[:, :nvalid]
                fd = grown

            r, v, ok = propagate(sa, tg[nvalid:needed])
            chunk, _, _ = bistatic_doppler(r, v, self.geo)
            _, el_rg, _ = az_el(r, self.geo.rx, self.geo.Mrx)
            ok &= el_rg > -1.0
            if zone_only:
                az_tg, el_tg, _ = az_el(r, self.geo.tx, self.geo.Mtx)
                ok &= ((el_tg >= GRAVES_EL[0] - 8) & (el_tg <= GRAVES_EL[1] + 8)
                       & (az_tg >= GRAVES_AZ[0] - 8) & (az_tg <= GRAVES_AZ[1] + 8))
            fd[:, nvalid:needed] = np.where(ok, chunk, np.nan)
            nvalid = needed

        if fd.nbytes <= self._curve_cache_max_bytes:
            self._curve_cache[key] = (sa, fd, nvalid)
            self._curve_cache_bytes += fd.nbytes
            while (len(self._curve_cache) > self._curve_cache_limit
                   or self._curve_cache_bytes > self._curve_cache_max_bytes):
                oldest = next(iter(self._curve_cache))
                # Plain dicts preserve insertion order on supported Python versions.
                _, old_fd, _ = self._curve_cache.pop(oldest)
                self._curve_cache_bytes -= old_fd.nbytes

        return sa, fd[:, :len(tg)]

    def prefilter(self, t):
        if self.cat.sa is None or self.geo is None:
            return np.zeros(0, dtype=int)
        if self._pf_ver != self.cat.version:
            self._pf.clear()
            self._pf_ver = self.cat.version
        key = int(t // 10)
        if key in self._pf:
            return self._pf[key]
        r, _, ok = propagate(self.cat.sa, np.array([key * 10.0 + 5.0]))
        r = r[:, 0]
        _, el_t, _ = az_el(r, self.geo.tx, self.geo.Mtx)
        _, el_r, _ = az_el(r, self.geo.rx, self.geo.Mrx)
        alt = np.linalg.norm(r, axis=-1) - R_EARTH
        m = ok[:, 0] & (el_t > -3.0) & (el_r > -4.0) & (alt > 120.0)
        idx = np.nonzero(m)[0]
        if len(self._pf) > 64:
            self._pf.clear()
        self._pf[key] = idx
        return idx

    @staticmethod
    def measure(pts):
        t, f, s = pts[:, 0], pts[:, 1], pts[:, 2]
        span = float(t[-1] - t[0])
        tm = 0.5 * (t[0] + t[-1])
        f_mid, slope = float(np.median(f)), 0.0
        if len(t) >= 4 and span > 1.0:
            deg = 2 if (span > 8.0 and len(t) >= 8) else 1
            p = np.polyfit(t - tm, f, deg)
            f_mid = float(np.polyval(p, 0.0))
            slope = float(np.polyval(np.polyder(p), 0.0))
        zc = None
        sg = np.sign(f)
        ch = np.nonzero(sg[:-1] * sg[1:] < 0)[0]
        if len(ch):
            i = ch[0]
            zc = float(t[i] + (t[i + 1] - t[i]) * (-f[i]) / (f[i + 1] - f[i]))
        return {"t0": float(t[0]), "t1": float(t[-1]), "tm": tm, "span": span, "n": int(len(t)),
                "f_mid": f_mid, "slope": slope, "f_start": float(f[0]), "f_end": float(f[-1]),
                "peak_snr": float(s.max()), "rr_sum_kms": -LAMBDA_M * f_mid / 1000.0,
                "zero_cross": zc}

    def match(self, pts, cfg):
        with self.cat.lock:
            return self._match(pts, cfg)

    def _match(self, pts, cfg):
        pts = pts[np.argsort(pts[:, 0])]
        if len(pts) > 150:
            pts = pts[np.linspace(0, len(pts) - 1, 150).astype(int)]
        meas = self.measure(pts)
        res = {"t": time.time(), "meas": meas, "cands": [], "near": [], "status": "UNKNOWN",
               "n_checked": 0}
        if meas["span"] < 1.2:
            res["status"] = "TRACKING"
            return res
        t, f = pts[:, 0], pts[:, 1]
        t0, t1, tm = meas["t0"], meas["t1"], meas["tm"]
        idx = np.unique(np.concatenate([self.prefilter(t0), self.prefilter(tm), self.prefilter(t1)]))
        res["n_checked"] = int(len(idx))
        if len(idx) == 0:
            return res

        long_tr = meas["span"] >= LONG_SPAN_S and meas["n"] >= LONG_MIN_PTS
        res["long"] = bool(long_tr)
        learned = cfg.get("learned_offset")
        maxdt = float(cfg.get("max_dt_s", 2.0))
        maxoff = float(cfg.get("max_offset_hz", 10.0))
        if learned is None and long_tr:
            maxoff = max(maxoff, 25.0)
        rms_thr = float(cfg.get("rms_thr_hz", 8.0))
        carriers = parse_carriers(cfg.get("carriers", "0"))
        f = f - (float(learned) if learned is not None else 0.0)

        tg = np.arange(t0 - maxdt - 2.0, t1 + maxdt + 3.0, 1.0)
        sa, fd = self._doppler_grid(idx, tg, cfg.get("zone_only", True))

        ns = len(idx)
        b_sc = np.full(ns, np.inf)
        b_rms = np.full(ns, np.inf)
        b_dt = np.zeros(ns)
        b_c = np.zeros(ns)
        b_co = np.zeros(ns)
        b_in = np.zeros(ns)
        inl_tol = max(3.0 * rms_thr, 15.0)
        for d in np.arange(-maxdt, maxdt + 1e-9, 0.25):
            x = t + d - tg[0]
            i0 = np.clip(np.floor(x).astype(int), 0, len(tg) - 2)
            fr = x - i0
            left, right = fd[:, i0], fd[:, i0 + 1]
            # The original median rejects any row with a masked sample.
            # Both endpoints are required, even when the interpolation weight is zero.
            valid = np.flatnonzero(np.isfinite(left).all(axis=1)
                                   & np.isfinite(right).all(axis=1))
            if not valid.size:
                continue
            fp = left[valid] * (1.0 - fr) + right[valid] * fr
            for co in carriers:
                rr = f[None, :] - fp - co
                c = np.clip(np.median(rr, axis=1), -maxoff, maxoff)
                e = rr - c[:, None]
                rms = np.sqrt(np.mean(np.minimum(e * e, 2500.0), axis=1))
                inl = np.mean(np.abs(e) <= inl_tol, axis=1)
                sc = rms + 0.8 * abs(d) + 0.05 * np.abs(c)
                sc = np.where(np.isfinite(sc), sc, np.inf)
                better = sc < b_sc[valid]
                b = valid[better]
                b_sc[b], b_rms[b], b_dt[b], b_c[b], b_co[b], b_in[b] = (
                    sc[better], rms[better], d, c[better], co, inl[better])

        rm, vm, _ = propagate(sa, np.array([tm]))
        rm, vm = rm[:, 0], vm[:, 0]
        az_r, el_r, rng_r = az_el(rm, self.geo.rx, self.geo.Mrx)
        az_t, el_t, rng_t = az_el(rm, self.geo.tx, self.geo.Mtx)
        alt = np.linalg.norm(rm, axis=-1) - R_EARTH
        vin = vm + np.stack([-OMEGA_E * rm[:, 1], OMEGA_E * rm[:, 0], np.zeros(ns)], axis=-1)
        speed = np.linalg.norm(vin, axis=-1)
        gain, ang = ant_gain_db(az_r, el_r, float(cfg.get("ant_az", 0)), float(cfg.get("ant_el", 0)),
                                float(cfg.get("ant_bw", 40)), float(cfg.get("ant_fb_db", 15)))
        zpen, inzone = graves_zone(az_t, el_t)
        apen = np.minimum(np.maximum(0.0, ang - float(cfg.get("ant_bw", 40)) / 2.0) * 0.05, 5.0)
        total = b_sc + zpen + apen
        rcs = self.cat.rcs[idx]
        sig_idx = meas["peak_snr"] - gain + 20 * np.log10(rng_t) + 20 * np.log10(rng_r)
        K = cfg.get("calib_K")

        def cand(j):
            gi = int(idx[j])
            d = {"name": self.cat.names[gi], "norad": int(self.cat.norad[gi]),
                 "type": self.cat.types[gi], "rms": float(b_rms[j]), "dt": float(b_dt[j]),
                 "offset": float(b_c[j]), "carrier": float(b_co[j]), "inlier": float(b_in[j]),
                 "score": float(total[j]), "alt_km": float(alt[j]), "speed_kms": float(speed[j]),
                 "az_rx": float(az_r[j]), "el_rx": float(el_r[j]), "rng_rx": float(rng_r[j]),
                 "az_tx": float(az_t[j]), "el_tx": float(el_t[j]), "rng_tx": float(rng_t[j]),
                 "sector": graves_sector(float(az_t[j])), "in_zone": bool(inzone[j]),
                 "gain_db": float(gain[j]), "off_axis": float(ang[j]),
                 "rcs_cat": float(rcs[j]), "rcs_src": self.cat.rcs_src[gi],
                 "sigma_index_db": float(sig_idx[j]),
                 "rcs_est": (float(10 ** ((sig_idx[j] - K) / 10.0)) if K is not None else None)}
            return d

        order = np.argsort(total)
        accept = (b_rms <= rms_thr) & (b_in >= 0.7) & np.isfinite(total)
        acc = [int(j) for j in order if accept[j]]
        res["n_accept"] = len(acc)
        if not acc:
            res["status"] = "UNKNOWN" if long_tr else "SHORT"
            res["near"] = [cand(int(j)) for j in order[:3] if np.isfinite(total[j])]
        else:
            b0 = acc[0]
            unique = len(acc) == 1 or (total[acc[1]] - total[b0]) > max(3.0, 0.5 * total[b0])
            if long_tr:
                res["status"] = "MATCHED" if unique else "AMBIGUOUS"
            else:
                res["status"] = "POSSIBLE" if (unique and b_rms[b0] <= 0.7 * rms_thr) else "SHORT"
            res["cands"] = [cand(j) for j in acc[:8]]
        return res

    def predictions(self, t_now, window_s, n_top, cfg):
        """Return predicted Doppler curves for the waterfall overlay."""
        with self.cat.lock:
            return self._predictions(t_now, window_s, n_top, cfg)

    def _predictions(self, t_now, window_s, n_top, cfg):
        if self.cat.sa is None or self.geo is None:
            return []
        idx = np.unique(np.concatenate([self.prefilter(t_now - window_s),
                                        self.prefilter(t_now - window_s / 2), self.prefilter(t_now)]))
        if len(idx) == 0:
            return []
        sa = self.cat.subset(idx)
        tg = np.arange(t_now - window_s, t_now + 1.0, 2.0)
        r, v, ok = propagate(sa, tg)
        fd, rt, rr = bistatic_doppler(r, v, self.geo)
        az_t, el_t, _ = az_el(r, self.geo.tx, self.geo.Mtx)
        az_r, el_r, _ = az_el(r, self.geo.rx, self.geo.Mrx)
        zone = ok & (el_t >= GRAVES_EL[0] - 5) & (el_t <= GRAVES_EL[1] + 5) & \
            (az_t >= GRAVES_AZ[0] - 5) & (az_t <= GRAVES_AZ[1] + 5) & (el_r > 0)
        gain, _ = ant_gain_db(az_r, el_r, float(cfg.get("ant_az", 0)), float(cfg.get("ant_el", 0)),
                              float(cfg.get("ant_bw", 40)), float(cfg.get("ant_fb_db", 15)))
        strength = (10 * np.log10(self.cat.rcs[idx])[:, None] + gain
                    - 20 * np.log10(rt) - 20 * np.log10(rr))
        if cfg.get("pred_beam_filter"):
            bw = max(1.0, float(cfg.get("ant_bw", 40)))
            horizontal = max(1.0, float(cfg.get("pred_beam_h", 0)) or bw)
            vertical = max(1.0, float(cfg.get("pred_beam_v", 0)) or bw)
            az = np.radians(az_r - float(cfg.get("ant_az", 0)))
            el = np.radians(el_r)
            tilt = math.radians(float(cfg.get("ant_el", 0)))
            forward = np.cos(el) * np.cos(az) * math.cos(tilt) + np.sin(el) * math.sin(tilt)
            cross = np.cos(el) * np.sin(az)
            up = np.sin(el) * math.cos(tilt) - np.cos(el) * np.cos(az) * math.sin(tilt)
            angle = np.degrees(np.arctan2(np.hypot(cross, up), forward))
            direction = np.arctan2(up, cross)
            loss = 12.0 * ((angle * np.cos(direction) / horizontal) ** 2
                           + (angle * np.sin(direction) / vertical) ** 2)
            zone &= (forward > 0) & (loss <= 6.0)
            strength = strength - gain - loss
        strength = np.where(zone, strength, -np.inf)
        smax = strength.max(axis=1)
        good = np.nonzero(np.isfinite(smax))[0]
        good = good[np.argsort(-smax[good])][:int(n_top)]
        out = []
        for j in good:
            gi = int(idx[j])
            out.append({"name": self.cat.names[gi], "norad": int(self.cat.norad[gi]),
                        "t": tg, "fd": np.where(zone[j], fd[j], np.nan), "strength": float(smax[j])})
        return out


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
class MoonPredictor:
    def __init__(self, log=print):
        self.ok = False
        try:
            from skyfield.api import Loader, wgs84
            ld = Loader(str(APP_DIR / "skyfield"))
            self.ts = ld.timescale()
            eph = ld("de421.bsp")
            self.earth, self.moon, self.wgs84 = eph["earth"], eph["moon"], wgs84
            self.ok = True
        except Exception as e:
            log(f"Lunar prediction disabled (skyfield or de421 unavailable): {e}")

    def doppler(self, t_unix, lat, lon, h_m):
        if not self.ok:
            return None
        tx = self.earth + self.wgs84.latlon(GRAVES_LAT, GRAVES_LON, elevation_m=GRAVES_H_KM * 1000)
        rx = self.earth + self.wgs84.latlon(lat, lon, elevation_m=h_m)

        def obs(o, tu):
            tt = self.ts.from_datetime(datetime.fromtimestamp(tu, tz=timezone.utc))
            alt, _, dist = o.at(tt).observe(self.moon).apparent().altaz()
            return dist.km, alt.degrees

        rt1, elt = obs(tx, t_unix)
        rt2, _ = obs(tx, t_unix + 1.0)
        rr1, elr = obs(rx, t_unix)
        rr2, _ = obs(rx, t_unix + 1.0)
        return {"fd": -(F0_HZ / C_KMS) * ((rt2 - rt1) + (rr2 - rr1)), "el_tx": elt, "el_rx": elr,
                "visible": elt > 0 and elr > 0}


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
class Spectrogram:
    """Track the noise floor separately for each frequency bin.
    SNR is instantaneous power divided by that bin’s noise floor.
    This reduces false detections from passband shape and fixed carriers."""

    WARMUP = 20

    def __init__(self, fs, nfft, hop, lo, hi):
        self.fs, self.nfft, self.hop = fs, nfft, hop
        self.win = np.hanning(nfft).astype(np.float64)
        freqs = np.fft.rfftfreq(nfft, 1.0 / fs)
        self.sel = (freqs >= lo) & (freqs <= hi)
        self.freqs = freqs[self.sel]
        self.binw = fs / nfft
        self.buf = np.zeros(0, dtype=np.float64)
        self.t_start = None
        self.nf = None
        self.nframes = 0
        self._mask = np.zeros(len(self.freqs), dtype=bool)

    @property
    def ready(self):
        return self.nframes > self.WARMUP

    def feed(self, x, t_first):
        exp = None if self.t_start is None else self.t_start + len(self.buf) / self.fs
        if exp is None or abs(exp - t_first) > 0.3:
            self.t_start = t_first - len(self.buf) / self.fs
        self.buf = np.concatenate([self.buf, x.astype(np.float64)])
        frames = []
        while len(self.buf) >= self.nfft:
            seg = self.buf[:self.nfft]
            tc = self.t_start + 0.5 * self.nfft / self.fs
            p = (np.abs(np.fft.rfft(seg * self.win)) ** 2)[self.sel] + 1e-20
            self.nframes += 1
            if self.nf is None:
                self.nf = p.copy()
            elif self.nframes <= self.WARMUP:
                self.nf += (p - self.nf) / self.nframes
            else:
                quiet = p < 4.0 * self.nf
                self.nf[quiet] += 0.02 * (p[quiet] - self.nf[quiet])
                self.nf[~quiet] += 0.001 * (p[~quiet] - self.nf[~quiet])
            snr = 10 * np.log10(p / self.nf)
            impulsive = np.mean(snr > 8.0) > 0.02
            if self.nframes % 4 == 0 or self.nframes == self.WARMUP + 1:
                self._update_mask()
            frames.append((tc, snr, impulsive))
            self.buf = self.buf[self.hop:]
            self.t_start += self.hop / self.fs
        return frames

    def _update_mask(self):
        nfdb = 10 * np.log10(self.nf)
        pad = np.pad(nfdb, 25, mode="edge")
        local = np.median(np.lib.stride_tricks.sliding_window_view(pad, 51), axis=1)
        birdie = (nfdb - local) > 6.0
        outband = nfdb < (np.median(nfdb) - 15.0)
        m = birdie | outband
        if m.any():
            m = np.lib.stride_tricks.sliding_window_view(np.pad(m, 3), 7).any(axis=1)
        self._mask = m

    def mask(self):
        return self._mask


def find_peaks(snr, thr, mask, maxn=8):
    pad = np.pad(snr, 3, mode="edge")
    mx = np.lib.stride_tricks.sliding_window_view(pad, 7).max(axis=1)
    c = np.nonzero((snr > thr) & (snr >= mx) & ~mask)[0]
    if len(c) > maxn:
        c = c[np.argsort(-snr[c])][:maxn]
    out = []
    for i in c:
        d = 0.0
        if 0 < i < len(snr) - 1:
            a, b, cc = snr[i - 1], snr[i], snr[i + 1]
            den = a - 2 * b + cc
            if den < 0:
                d = float(np.clip(0.5 * (a - cc) / den, -0.5, 0.5))
        out.append((int(i), d, float(snr[i])))
    return out


RUN_MAX_GAP_S = 0.6
RUN_MIN_LEN = 3
# Until a track has a measured slope, its next point may lie anywhere a LEO bistatic Doppler
# rate allows. Short GRAVES pings near the zero-Doppler crossing commonly sweep 20-50 Hz/s.
UNKNOWN_SLOPE_HZ_S = 60.0
KNOWN_SLOPE_UNC_HZ_S = 3.0
# A short unconfirmed echo sweeping faster than this is a satellite ping, not a meteor.
METEOR_MAX_SLOPE_HZ_S = 8.0


class Track:
    """Doppler track validated by runs of consecutive spectral detections.
    Only runs of at least RUN_MIN_LEN frames contribute valid points."""

    def __init__(self, tid, t, f, s):
        self.id = tid
        self.raw = [(t, f, s)]
        self.run = [(t, f, s)]
        self.pts = []
        self.slope = 0.0
        self.closed = False
        self.kind = "SAT"
        self.status = "TRACKING"
        self.result = None
        self.last_match_n = 0
        self.finalized = False
        self.par = None
        self.min_peak = 0.0
        self.slope_known = False

    @property
    def n(self):
        return len(self.pts)

    @property
    def t0(self):
        return self.pts[0][0] if self.pts else self.raw[0][0]

    @property
    def t_last(self):
        return self.pts[-1][0] if self.pts else self.raw[-1][0]

    @property
    def span(self):
        return self.t_last - self.t0

    @property
    def raw_span(self):
        return self.raw[-1][0] - self.raw[0][0]

    @property
    def confirmed(self):
        return self.n >= 5 and self.span >= 1.2 and self.peak >= self.min_peak

    @property
    def peak(self):
        return max(p[2] for p in (self.pts or self.raw))

    def ref_point(self):
        """Use the current run if established, otherwise the last valid point."""
        if len(self.run) >= 2 or not self.pts:
            return self.run[-1]
        return self.pts[-1]

    def add(self, t, f, s):
        p = (t, f, s)
        self.raw.append(p)
        if t - self.run[-1][0] <= RUN_MAX_GAP_S:
            self.run.append(p)
        else:
            self.run = [p]
        if len(self.run) == RUN_MIN_LEN:
            self.pts.extend(self.run)
        elif len(self.run) > RUN_MIN_LEN:
            self.pts.append(p)
        rec = [q for q in self.pts[-80:] if q[0] >= t - 8.0]
        if 1 < len(self.run) < RUN_MIN_LEN:
            rec = rec + self.run
        if len(rec) >= 3 and rec[-1][0] - rec[0][0] > 0.5:
            a = np.array(rec)
            self.slope = float(np.polyfit(a[:, 0] - t, a[:, 1], 1)[0])
            self.slope_known = True

    def raw_slope(self):
        """Doppler rate (Hz/s) over all raw detections, or None when too short to measure."""
        if len(self.raw) < 3 or self.raw_span < 0.4:
            return None
        a = np.array(self.raw)
        return float(np.polyfit(a[:, 0] - a[0, 0], a[:, 1], 1)[0])

    def best(self):
        if self.result and self.result.get("cands"):
            return self.result["cands"][0]
        return None


class Tracker:
    def __init__(self):
        self.next_id = 1
        self.active = []
        self.recent = []
        self.meteors = 0
        self.pings = 0

    def update(self, t, peaks, thr):
        pairs = []
        for ti, tr in enumerate(self.active):
            rt, rf, _ = tr.ref_point()
            gap = t - rt
            pred = rf + tr.slope * gap
            rate_unc = KNOWN_SLOPE_UNC_HZ_S if tr.slope_known else UNKNOWN_SLOPE_HZ_S
            gate = min(10.0 + rate_unc * gap, 60.0)
            for pi, (f, s) in enumerate(peaks):
                d = abs(f - pred)
                if d <= gate:
                    pairs.append((d, ti, pi))
        pairs.sort()
        used_t, used_p = set(), set()
        for d, ti, pi in pairs:
            if ti in used_t or pi in used_p:
                continue
            used_t.add(ti)
            used_p.add(pi)
            f, s = peaks[pi]
            self.active[ti].add(t, f, s)
        for pi, (f, s) in enumerate(peaks):
            if pi not in used_p and s >= thr + 3.0:
                tr = Track(self.next_id, t, f, s)
                tr.min_peak = thr + 4.0
                self.active.append(tr)
                self.next_id += 1
        for tr in list(self.active):
            limit = TRACK_GAP_S if tr.pts else 1.5
            if t - tr.t_last > limit:
                tr.closed = True
                self.active.remove(tr)
                if not tr.confirmed:
                    if tr.raw_span < 1.5 and tr.peak >= thr + 3.0 and len(tr.raw) >= 2:
                        sl = tr.raw_slope()
                        if sl is not None and abs(sl) > METEOR_MAX_SLOPE_HZ_S:
                            # chirped short echo: a satellite ping too brief to confirm
                            tr.kind, tr.status, tr.finalized = "PING", "PING", True
                            self.pings += 1
                        else:
                            tr.kind, tr.status, tr.finalized = "METEOR", "METEOR", True
                            self.meteors += 1
                        self.recent.append(tr)
                    continue
                self.recent.append(tr)
        cut = t - 900.0
        self.recent = [tr for tr in self.recent if tr.t_last > cut or not tr.finalized][-400:]

    def all(self):
        return self.active + self.recent


class Waterfall:
    def __init__(self, ncols, nrows):
        self.img = np.zeros((nrows, ncols), dtype=np.float32)
        self.idx = 0
        self.t_last = None

    def push(self, t, row):
        self.img[self.idx] = row
        self.idx = (self.idx + 1) % self.img.shape[0]
        self.t_last = t

    def ordered(self):
        return np.roll(self.img, -self.idx, axis=0)


class WavRecorder:
    """Record 16-bit WAV and write receiver settings and start time to JSON.
    The recording can be analyzed again with Play WAV."""

    def __init__(self, cfg, fs, log=print):
        import wave
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        self.path = LOG_DIR / f"rec_{stamp}Z.wav"
        self.wf = wave.open(str(self.path), "wb")
        self.wf.setnchannels(1)
        self.wf.setsampwidth(2)
        self.wf.setframerate(fs)
        self.cfg, self.fs, self.log = cfg, fs, log
        self.t_start = None
        self.lock = threading.Lock()
        log(f"Recording: {self.path}")

    def write(self, x, t):
        with self.lock:
            if self.wf is None:
                return
            if self.t_start is None:
                self.t_start = t
                meta = {"t_start": t, "fs": self.fs, "dial_mhz": self.cfg["dial_mhz"],
                        "mode": self.cfg["mode"], "ref_err_10mhz_hz": self.cfg["ref_err_10mhz_hz"],
                        "locator": self.cfg.get("locator"), "ant_az": self.cfg.get("ant_az"),
                        "utc": utc_str(t, "%Y-%m-%d %H:%M:%S.%f")}
                self.path.with_suffix(".json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
            self.wf.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())

    def close(self):
        with self.lock:
            if self.wf is not None:
                self.wf.close()
                self.wf = None
                self.log(f"Recording closed: {self.path.name}")


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
CSV_FIELDS = ["utc_start", "utc_end", "track_id", "status", "n", "span_s", "f_start_hz", "f_end_hz",
              "f_mid_hz", "slope_hz_s", "peak_snr_db", "best_name", "norad", "rms_hz", "dt_s",
              "offset_hz", "carrier_hz", "alt_km", "speed_kms", "az_rx", "el_rx", "range_rx_km",
              "az_tx", "el_tx", "graves_sector", "rcs_cat_m2", "rcs_est_m2", "parallel",
              "alternatives"]


class Engine:
    def __init__(self, log=print):
        self.log = log
        self.lock = threading.RLock()
        self.catalog = Catalog()
        self.geo = None
        self.matcher = Matcher(self.catalog, None)
        self.cfg = dict(DEFAULTS)
        self.running = False
        self.tracker = Tracker()
        self.spec = None
        self.disp = None
        self.dop_axis = None
        self.order = None
        self.preds = []
        self.moon_info = None
        self.moon = None
        self.events = queue.Queue()
        self._stop = threading.Event()
        self._threads = []
        self.stream = None
        self.audio_q = queue.Queue(maxsize=400)
        self.overflows = 0
        self.impulses = 0
        self.meteor_view = None
        self.recorder = None
        self.replaying = False
        self._off_hist = []

    # --- ayarlar ---
    def set_cfg(self, cfg):
        with self.lock:
            old = self.cfg
            self.cfg = dict(cfg)
            if (self.geo is None or old.get("locator") != cfg.get("locator")
                    or old.get("rx_alt_m") != cfg.get("rx_alt_m")):
                lat, lon = locator_to_latlon(cfg["locator"])
                self.geo = Geometry(lat, lon, float(cfg.get("rx_alt_m", 0)) / 1000.0)
                self.matcher.reset(self.geo)
                self.meteor_view = meteor_common_view(self.geo)

    def dial_true_hz(self, cfg=None):
        c = cfg or self.cfg
        return float(c["dial_mhz"]) * 1e6 * (1.0 + float(c["ref_err_10mhz_hz"]) / 10e6)
    def _setup(self, cfg, fs):
        self.set_cfg(cfg)
        nfft = int(2 ** round(math.log2(fs * 0.34)))
        hop = int(round(fs * FRAME_HOP_S))
        self.spec = Spectrogram(fs, nfft, hop, float(cfg["audio_lo"]), float(cfg["audio_hi"]))
        dt = self.dial_true_hz(cfg)
        if cfg["mode"] == "LSB":
            dop = dt - self.spec.freqs - F0_HZ
        else:
            dop = dt + self.spec.freqs - F0_HZ
        self.order = np.argsort(dop)
        self.dop_axis = dop[self.order]
        nrows = int(float(cfg["waterfall_s"]) / FRAME_HOP_S)
        self.disp = Waterfall(len(self.dop_axis), nrows)
        self.tracker = Tracker()
        self.preds, self.moon_info = [], None
        self.impulses = self.overflows = 0
        self._stop.clear()
        self.audio_q = queue.Queue(maxsize=400)
        return nfft

    def _start_threads(self, extra=None):
        self.running = True
        self._threads = [threading.Thread(target=self._proc_loop, daemon=True),
                         threading.Thread(target=self._match_loop, daemon=True)]
        if extra is not None:
            self._threads.append(threading.Thread(target=extra, daemon=True))
        for th in self._threads:
            th.start()

    def start(self, cfg, device_index):
        import sounddevice as sd
        fs = int(cfg["samplerate"])
        nfft = self._setup(cfg, fs)
        self.replaying = False
        dev = sd.query_devices(device_index)
        ch = 1 if dev["max_input_channels"] < 2 else 2

        def cb(indata, frames, time_info, status):
            if status:
                self.overflows += 1
            t = time.time() - frames / fs
            try:
                self.audio_q.put_nowait((indata[:, 0].copy(), t))
            except queue.Full:
                self.overflows += 1

        self.recorder = WavRecorder(cfg, fs, self.log) if cfg.get("record_wav") else None
        self.stream = sd.InputStream(device=device_index, channels=ch, samplerate=fs,
                                     blocksize=int(fs * 0.1), dtype="float32", callback=cb)
        self.stream.start()
        self._start_threads()
        self.log(f"Started: {dev['name']} @ {fs} Hz, FFT {nfft} ({fs / nfft:.2f} Hz/bin), "
                 f"Doppler range {self.dop_axis[0]:+.0f}…{self.dop_axis[-1]:+.0f} Hz. "
                 f"Learning the noise floor for the first ~5 s.")

    def start_replay(self, cfg, path, speed="4"):
        """Process a recorded WAV and its metadata as a live stream."""
        import wave
        path = Path(path)
        meta = {}
        jp = path.with_suffix(".json")
        if jp.exists():
            try:
                meta = json.loads(jp.read_text(encoding="utf-8"))
            except Exception:
                meta = {}
        cfg = dict(cfg)
        for k in ("dial_mhz", "mode", "ref_err_10mhz_hz"):
            if k in meta:
                cfg[k] = meta[k]
        wf = wave.open(str(path), "rb")
        fs = wf.getframerate()
        nch, sw = wf.getnchannels(), wf.getsampwidth()
        if sw != 2:
            wf.close()
            raise ValueError("Only 16-bit PCM WAV is supported")
        t_start = float(meta.get("t_start", path.stat().st_mtime - wf.getnframes() / fs))
        if "t_start" not in meta:
            self.log("Missing JSON metadata. The start time was estimated from the file timestamp, which can affect matching.")
        nfft = self._setup(cfg, fs)
        self.replaying = True
        self.recorder = None
        sp = None if str(speed).lower() in ("max", "maks") else max(0.1, float(speed))
        total = wf.getnframes() / fs

        def feeder():
            blk = int(fs * 0.1)
            pos = 0
            try:
                while not self._stop.is_set():
                    raw = wf.readframes(blk)
                    if not raw:
                        break
                    x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
                    if nch > 1:
                        x = x.reshape(-1, nch)[:, 0]
                    item = (x, t_start + pos / fs)
                    pos += len(x)
                    while not self._stop.is_set():
                        try:
                            self.audio_q.put(item, timeout=0.5)
                            break
                        except queue.Full:
                            continue
                    if sp is not None:
                        time.sleep(len(x) / fs / sp)
            finally:
                wf.close()
            while not self.audio_q.empty() and not self._stop.is_set():
                time.sleep(0.2)
            time.sleep(0.5)
            with self.lock:
                self.tracker.update(t_start + total + TRACK_GAP_S + 1.0, [],
                                    float(self.cfg.get("snr_thr_db", 9.0)))
            self.log(f"WAV playback finished: {path.name}")
            self.events.put(("replay_done", str(path)))

        self._start_threads(feeder)
        self.log(f"Playing WAV: {path.name} ({total:.0f} s, {fs} Hz, speed {speed}x), "
                 f"receiver {float(cfg['dial_mhz']):.6f} MHz {cfg['mode']}")

    def stop(self):
        self._stop.set()
        try:
            if self.stream is not None:
                self.stream.stop()
                self.stream.close()
        except Exception:
            pass
        self.stream = None
        for th in self._threads:
            th.join(timeout=3)
        self._threads = []
        if self.recorder is not None:
            self.recorder.close()
            self.recorder = None
        with self.lock:
            for tr in list(self.tracker.active):
                tr.closed = True
                if tr.confirmed:
                    self.tracker.recent.append(tr)
            self.tracker.active = []
        self._run_matches(force_all=True)
        self.running = False
        self.log("Stopped")
    def process_block(self, x, t):
        thr = float(self.cfg.get("snr_thr_db", 9.0))
        if self.recorder is not None:
            self.recorder.write(x, t)
        for tc, snr, impulsive in self.spec.feed(x, t):
            row = snr[self.order]
            peaks = []
            if self.spec.ready and not impulsive:
                mask = self.spec.mask()[self.order]
                pk = find_peaks(row, thr, mask)
                peaks = [(float(self.dop_axis[i] + d * self.spec.binw), s) for i, d, s in pk]
            elif impulsive:
                self.impulses += 1
            with self.lock:
                self.tracker.update(tc, peaks, thr)
                self.disp.push(tc, row)

    def clock(self):
        """Return the live or recorded audio timestamp."""
        if self.disp is not None and self.disp.t_last is not None:
            return self.disp.t_last
        return time.time()

    def _proc_loop(self):
        while not self._stop.is_set():
            try:
                x, t = self.audio_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.process_block(x, t)
            except Exception:
                self.log("Processing error:\n" + traceback.format_exc())

    def _match_loop(self):
        last_pred = last_moon = 0.0
        while not self._stop.is_set():
            self._stop.wait(1.0)
            if self._stop.is_set():
                break
            try:
                now = self.clock()
                if abs(now - last_moon) > 15.0:
                    last_moon = now
                    self._update_moon(now)
                self._run_matches()
                if self.cfg.get("show_pred") and abs(now - last_pred) > 6.0:
                    last_pred = now
                    with self.lock:
                        cfg = dict(self.cfg)
                    p = self.matcher.predictions(now, float(cfg["waterfall_s"]), int(cfg["pred_n"]), cfg)
                    with self.lock:
                        self.preds = p
            except Exception:
                self.log("Matching error:\n" + traceback.format_exc())

    def _update_moon(self, now):
        if self.moon is None:
            self.moon = MoonPredictor(self.log)
        if self.moon.ok and self.geo is not None:
            try:
                mi = self.moon.doppler(now, self.geo.rx_lat, self.geo.rx_lon, self.geo.rx_h_km * 1000)
                mi["t"] = now
                with self.lock:
                    self.moon_info = mi
            except Exception as e:
                self.log(f"Lunar calculation error: {e}")

    def _run_matches(self, force_all=False):
        jobs = []
        with self.lock:
            cfg = dict(self.cfg)
            mi = self.moon_info
            for tr in self.tracker.all():
                if tr.finalized or tr.kind != "SAT":
                    continue
                if not tr.confirmed:
                    continue
                pts = np.array(tr.pts)
                if mi and mi.get("visible") and abs(np.median(pts[:, 1]) - mi["fd"]) < 15 and abs(tr.slope) < 1.0:
                    tr.kind, tr.status = "MOON", "MOON"
                    if tr.closed:
                        tr.finalized = True
                    continue
                if tr.closed or force_all or tr.n - tr.last_match_n >= 6:
                    jobs.append((tr, pts, tr.closed))
        for tr, pts, closed in jobs:
            r = self.matcher.match(pts, cfg)
            with self.lock:
                tr.result = r
                tr.status = r["status"]
                tr.last_match_n = len(pts)
                if closed:
                    tr.finalized = True
            if closed:
                self._learn_offset(tr, cfg)
                self._finalize(tr, cfg)
        self._detect_parallel()
        self._link_fragments(cfg)

    def _learn_offset(self, tr, cfg):
        """Learn the median residual frequency offset from clear long tracks."""
        b = tr.best()
        thr = float(cfg.get("rms_thr_hz", 8.0))
        if tr.status != "MATCHED" or b is None or tr.span < 15.0 or b["rms"] > 0.6 * thr:
            return
        base = cfg.get("learned_offset")
        total = (float(base) if base is not None else 0.0) + b["offset"]
        self._off_hist.append(total)
        self._off_hist = self._off_hist[-15:]
        if len(self._off_hist) >= 3:
            new = float(np.median(self._off_hist))
            with self.lock:
                self.cfg["learned_offset"] = new
            self.events.put(("offset", new))
            self.log(f"Learned frequency offset: {new:+.1f} Hz ({len(self._off_hist)} matches)")

    def _link_fragments(self, cfg):
        """Link a short unmatched fragment to a nearby match of the same object."""
        thr = float(cfg.get("rms_thr_hz", 10.0))
        with self.lock:
            trs = [tr for tr in self.tracker.all() if tr.kind == "SAT" and tr.result]
            matched = [(tr, tr.best()) for tr in trs if tr.status == "MATCHED" and tr.best()]
            for tr in trs:
                if tr.status not in ("UNKNOWN", "SHORT"):
                    continue
                pool = tr.result.get("cands") or tr.result.get("near")
                if not pool:
                    continue
                nr = pool[0]
                if nr["rms"] > 3.0 * thr:
                    continue
                for other, b in matched:
                    if (b["norad"] == nr["norad"] and other is not tr
                            and tr.t0 < other.t_last + 60 and tr.t_last > other.t0 - 60):
                        tr.status = "FRAGMENT"
                        tr.result["cands"] = [nr]
                        tr.result["fragment_of"] = other.id
                        break

    def _detect_parallel(self):
        with self.lock:
            trs = [tr for tr in self.tracker.all() if tr.kind == "SAT" and tr.confirmed]
            snap = [(tr, np.array(tr.pts)) for tr in trs]
        for i in range(len(snap)):
            a, pa = snap[i]
            for j in range(i + 1, len(snap)):
                b, pb = snap[j]
                lo, hi = max(pa[0, 0], pb[0, 0]), min(pa[-1, 0], pb[-1, 0])
                if hi - lo < 3.0:
                    continue
                m = (pb[:, 0] >= lo) & (pb[:, 0] <= hi)
                if m.sum() < 4:
                    continue
                d = pb[m, 1] - np.interp(pb[m, 0], pa[:, 0], pa[:, 1])
                if np.std(d) < 4.0 and abs(np.mean(d)) > 6.0:
                    df = float(np.mean(d))
                    with self.lock:
                        a.par = (b.id, -df)
                        b.par = (a.id, df)

    def _finalize(self, tr, cfg):
        r = tr.result or {}
        meas = r.get("meas", {})
        best = tr.best()
        alts = "; ".join(f"{c['name']}[{c['norad']}] {c['rms']:.1f}Hz" for c in (r.get("cands") or [])[1:5])
        if not alts and r.get("near"):
            alts = "nearest rejected candidates: " + "; ".join(
                f"{c['name']}[{c['norad']}] {c['rms']:.1f}Hz" for c in r["near"])
        row = {
            "utc_start": utc_str(tr.t0, "%Y-%m-%d %H:%M:%S"),
            "utc_end": utc_str(tr.t_last, "%Y-%m-%d %H:%M:%S"),
            "track_id": tr.id, "status": tr.status, "n": tr.n, "span_s": f"{tr.span:.1f}",
            "f_start_hz": f"{meas.get('f_start', 0):.1f}", "f_end_hz": f"{meas.get('f_end', 0):.1f}",
            "f_mid_hz": f"{meas.get('f_mid', 0):.1f}", "slope_hz_s": f"{meas.get('slope', 0):.2f}",
            "peak_snr_db": f"{tr.peak:.1f}",
            "parallel": f"#{tr.par[0]} {tr.par[1]:+.1f}Hz" if tr.par else "",
            "alternatives": alts,
        }
        if best:
            row.update({
                "best_name": best["name"], "norad": best["norad"], "rms_hz": f"{best['rms']:.2f}",
                "dt_s": f"{best['dt']:+.2f}", "offset_hz": f"{best['offset']:+.1f}",
                "carrier_hz": f"{best['carrier']:+.0f}", "alt_km": f"{best['alt_km']:.0f}",
                "speed_kms": f"{best['speed_kms']:.2f}", "az_rx": f"{best['az_rx']:.1f}",
                "el_rx": f"{best['el_rx']:.1f}", "range_rx_km": f"{best['rng_rx']:.0f}",
                "az_tx": f"{best['az_tx']:.1f}", "el_tx": f"{best['el_tx']:.1f}",
                "graves_sector": best["sector"], "rcs_cat_m2": f"{best['rcs_cat']:.2f}",
                "rcs_est_m2": f"{best['rcs_est']:.2f}" if best["rcs_est"] is not None else "",
            })
            if (tr.status == "MATCHED" and best["norad"] in CALIB_IDS
                    and not best["rcs_src"].startswith("estimate")):
                k_new = best["sigma_index_db"] - 10 * math.log10(best["rcs_cat"])
                with self.lock:
                    k_old = self.cfg.get("calib_K")
                    k = k_new if k_old is None else 0.7 * float(k_old) + 0.3 * k_new
                    self.cfg["calib_K"] = k
                self.events.put(("calib", k))
                self.log(f"RCS calibration updated ({best['name']}): K = {k:.1f} dB")
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            p = LOG_DIR / f"echoes_{utc_str(tr.t0, '%Y%m%d')}.csv"
            new = not p.exists()
            with open(p, "a", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
                if new:
                    w.writeheader()
                w.writerow(row)
        except Exception as e:
            self.log(f"Could not write CSV: {e}")
        self.events.put(("final", tr.id))


# --------------------------------------------------------------------------
# Details metni (GUI ve self-test ortak)
# --------------------------------------------------------------------------
def describe_track(tr, tracks_by_id=None):
    r = tr.result or {}
    m = r.get("meas") or Matcher.measure(np.array(tr.pts))
    lines = [f"Track #{tr.id}   {utc_str(tr.t0)}–{utc_str(tr.t_last)} UTC   ({tr.span:.0f} s, {tr.n} points)   "
             f"Status: {tr.status}" + ("   [closed]" if tr.closed else "   [active]"),
             f"Measurement: midpoint f={m['f_mid']:+.1f} Hz   slope={m['slope']:+.2f} Hz/s   peak SNR={tr.peak:.1f} dB   "
             f"d(Rt+Rr)/dt={m['rr_sum_kms']:+.2f} km/s"
             + (f"   zero crossing {utc_str(m['zero_cross'])}" if m.get("zero_cross") else "")]
    if tr.par:
        other = tracks_by_id.get(tr.par[0]) if tracks_by_id else None
        nm = ""
        if other is not None and other.best():
            nm = f" → {other.best()['name']} [{other.best()['norad']}]"
        lines.append(f"PARALLEL TRACK: same shape as #{tr.par[0]}, Δf = {tr.par[1]:+.1f} Hz{nm}  "
                     f"(possibly the same object on another GRAVES carrier. Add Δf to Carrier offsets.)")
    if r.get("fragment_of"):
        lines.append(f"FRAGMENT: Part of track #{r['fragment_of']} from the same pass ("
                     f"too short to match on its own).")
    if r.get("n_checked") is not None:
        lines.append(f"Checked {r.get('n_checked', 0)} geometrically eligible objects.")

    def fmt(i, c):
        rcs_e = f"σ_estimate ≈ {c['rcs_est']:.2g} m²" if c["rcs_est"] is not None else \
            f"σ index {c['sigma_index_db']:.1f} dB (ISS calibration unavailable)"
        return [f" {i}) {c['name']} [{c['norad']}] {c['type'] or ''}   RMS {c['rms']:.1f} Hz   Δt {c['dt']:+.2f} s   "
                f"offset {c['offset']:+.1f} Hz   carrier {c['carrier']:+.0f} Hz   inliers {100 * c['inlier']:.0f}%",
                f"    Altitude {c['alt_km']:.0f} km   speed {c['speed_kms']:.2f} km/s   "
                f"Receiver az {c['az_rx']:.1f}° el {c['el_rx']:.1f}°  range {c['rng_rx']:.0f} km",
                f"    GRAVES az {c['az_tx']:.1f}° el {c['el_tx']:.1f}°  "
                f"(sector {c['sector'] or 'none'}{'' if c['in_zone'] else ', outside scan zone'})  Rt {c['rng_tx']:.0f} km",
                f"    Catalog RCS {c['rcs_cat']:.2g} m² ({c['rcs_src']})   {rcs_e}   "
                f"antenna {c['gain_db']:+.1f} dB (off axis {c['off_axis']:.0f}°)"]

    if r.get("cands"):
        lines.append("Candidates:")
        for i, c in enumerate(r["cands"], 1):
            lines += fmt(i, c)
    if r.get("status") == "SHORT":
        lines.append(f"SHORT PING: A track under {LONG_SPAN_S:.0f} s can fit many "
                     f"objects, so identification remains uncertain"
                     + (f" ({r.get('n_accept', 0)} objects within threshold)." if r.get("n_accept") else "."))
    elif r.get("status") == "POSSIBLE":
        lines.append("POSSIBLE: One strong candidate for this short ping.")
    if r.get("status") == "UNKNOWN":
        lines.append("No catalog object matched this Doppler curve.")
        lines.append("Possible causes include missing or stale TLEs (try Space-Track), "
                     "an orbital maneuver, or incorrect receiver frequency or offset.")
        if r.get("near"):
            lines.append("Nearest candidates outside the threshold:")
            for i, c in enumerate(r["near"], 1):
                lines += fmt(i, c)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Interface (Tkinter + Matplotlib)
# --------------------------------------------------------------------------
STATUS_COLORS = {"MATCHED": "#3ddc84", "AMBIGUOUS": "#ffb300", "UNKNOWN": "#ff4d4d",
                 "TRACKING": "#ffffff", "MOON": "#ffff66", "METEOR": "#66e0ff", "PING": "#ffb74d", "PARALLEL": "#d58cff",
                 "FRAGMENT": "#9fd3a0", "POSSIBLE": "#c6e377", "SHORT": "#9e9e9e"}
LABELLED = {"MATCHED", "AMBIGUOUS", "UNKNOWN", "POSSIBLE", "PARALLEL", "FRAGMENT", "MOON"}

FIELDS = [
    ("dial_mhz", "Receiver frequency (MHz)", float),
    ("ref_err_10mhz_hz", "Measured error at 10 MHz (Hz)", float),
    ("locator", "Locator", str),
    ("rx_alt_m", "Station altitude (m)", float),
    ("ant_az", "Antenna azimuth (°)", float),
    ("ant_el", "Antenna elevation (°)", float),
    ("ant_bw", "Antenna beamwidth (°)", float),
    ("ant_fb_db", "Antenna front-to-back ratio (dB)", float),
    ("snr_thr_db", "Detection SNR threshold (dB)", float),
    ("rms_thr_hz", "Match RMS threshold (Hz)", float),
    ("max_offset_hz", "Max frequency offset (±Hz)", float),
    ("max_dt_s", "Max TLE time shift (±s)", float),
    ("carriers", "GRAVES carrier offsets (Hz)", str),
    ("audio_lo", "Low audio cutoff (Hz)", float),
    ("audio_hi", "High audio cutoff (Hz)", float),
    ("waterfall_s", "Waterfall duration (s)", float),
    ("pred_beam_h", "Overlay horizontal HPBW (°; 0 = shared)", float),
    ("pred_beam_v", "Overlay vertical HPBW (°; 0 = shared)", float),
    ("pred_n", "Prediction overlay count", int),
    ("rotator_port", "Rotor port (COM3 or /dev/ttyUSB0, optional)", str),
    ("rotator_baud", "Rotor baud", int),
]
LIVE_KEYS = {"pred_beam_filter", "pred_beam_h", "pred_beam_v","ant_az", "ant_el", "ant_bw", "ant_fb_db", "snr_thr_db", "rms_thr_hz", "max_offset_hz",
             "max_dt_s", "carriers", "pred_n", "locator", "rx_alt_m", "zone_only", "show_pings",
             "learned_offset", "calib_K", "replay_speed"}


def spacetrack_vault():
    """Use the platform credential store without falling back to plaintext."""
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring as Vault
    elif sys.platform == "darwin":
        from keyring.backends.macOS import Keyring as Vault
    else:
        from keyring.backends.SecretService import Keyring as Vault
    vault = Vault()
    if vault.priority <= 0:
        raise RuntimeError("System credential store unavailable")
    return vault


def windows_move_size_probe():
    """Return a probe for the native Windows move/resize modal loop."""
    if sys.platform != "win32":
        return lambda: False
    import ctypes
    from ctypes import wintypes

    class GUIThreadInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("active", wintypes.HWND), ("focus", wintypes.HWND),
                    ("capture", wintypes.HWND), ("menu_owner", wintypes.HWND),
                    ("move_size", wintypes.HWND), ("caret", wintypes.HWND),
                    ("caret_rect", wintypes.RECT)]

    get_info = ctypes.windll.user32.GetGUIThreadInfo
    get_info.argtypes = (wintypes.DWORD, ctypes.POINTER(GUIThreadInfo))
    get_info.restype = wintypes.BOOL
    thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
    info = GUIThreadInfo(cbSize=ctypes.sizeof(GUIThreadInfo))

    def in_move_size():
        return bool(get_info(thread_id, ctypes.byref(info)) and info.flags & 0x0002)

    return in_move_size


class App:
    def __init__(self):
        import tkinter as tk
        from tkinter import ttk
        import matplotlib
        matplotlib.use("TkAgg")
        from matplotlib.figure import Figure
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg

        self.tk, self.ttk = tk, ttk
        self.cfg = load_config()
        self.logq = queue.Queue()
        self.engine = Engine(log=self.log)
        try:
            self.engine.set_cfg(self.cfg)
        except Exception as e:
            self.log(f"Locator error: {e}")
            self.cfg["locator"] = DEFAULTS["locator"]
            self.engine.set_cfg(self.cfg)

        self.root = tk.Tk()
        self.root.title(APP_TITLE)
        width = min(1600, max(1, self.root.winfo_screenwidth() - 64))
        height = min(950, max(1, self.root.winfo_screenheight() - 96))
        self.root.geometry(f"{width}x{height}")
        self.native_move_size = windows_move_size_probe()
        self.closing = False
        self.stop_thread = None
        self.last_configure = 0.0
        self.root.bind("<Configure>", self.window_configured, add="+")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        main = ttk.Panedwindow(self.root, orient="horizontal")
        main.pack(fill="both", expand=True)
        settings = ttk.Frame(main)
        right = ttk.Panedwindow(main, orient="vertical")
        main.add(settings, weight=0)
        main.add(right, weight=1)

        settings_canvas = tk.Canvas(settings, width=min(430, width // 2),
                                    highlightthickness=0, takefocus=True,
                                    background=ttk.Style().lookup("TFrame", "background"))
        settings_scroll = ttk.Scrollbar(settings, orient="vertical", command=settings_canvas.yview)
        settings_canvas.configure(yscrollcommand=settings_scroll.set)
        settings_scroll.pack(side="right", fill="y")
        settings_canvas.pack(side="left", fill="both", expand=True)
        left = ttk.Frame(settings_canvas, padding=6)
        settings_item = settings_canvas.create_window(0, 0, anchor="nw", window=left)
        left.bind("<Configure>", lambda _: settings_canvas.configure(
            scrollregion=settings_canvas.bbox(settings_item)))
        settings_canvas.bind("<Configure>", lambda event: settings_canvas.itemconfigure(
            settings_item, width=event.width))

        def scroll_settings(event):
            widget = event.widget
            while widget is not None and widget is not settings:
                widget = widget.master
            if widget is settings:
                units = (-1 if event.num == 4 else 1 if event.num == 5
                         else -int(event.delta / 120) if abs(event.delta) >= 120
                         else -1 if event.delta > 0 else 1 if event.delta < 0 else 0)
                settings_canvas.yview_scroll(units, "units")
                return "break"

        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.root.bind(sequence, scroll_settings, add="+")
        settings_canvas.bind("<Prior>", lambda _: settings_canvas.yview_scroll(-1, "pages"))
        settings_canvas.bind("<Next>", lambda _: settings_canvas.yview_scroll(1, "pages"))

        # --- ayar paneli ---
        r = 0
        ttk.Label(left, text="Audio input").grid(row=r, column=0, sticky="w")
        self.dev_var = tk.StringVar()
        self.dev_cb = ttk.Combobox(left, textvariable=self.dev_var, width=27, state="readonly")
        self.dev_cb.grid(row=r, column=1, sticky="we")
        ttk.Button(left, text="↻", width=3, command=self.refresh_devices).grid(row=r, column=2)
        r += 1
        ttk.Label(left, text="Audio host API").grid(row=r, column=0, sticky="w")
        self.api_var = tk.StringVar(value=self.cfg.get("hostapi", DEFAULT_HOSTAPI))
        self.api_cb = ttk.Combobox(left, textvariable=self.api_var, width=18, state="readonly")
        self.api_cb.grid(row=r, column=1, sticky="w")
        self.api_fallback = False
        self.api_cb.bind("<<ComboboxSelected>>", lambda _: self.choose_hostapi())
        r += 1
        ttk.Label(left, text="Sample rate (Hz)").grid(row=r, column=0, sticky="w")
        self.fs_var = tk.StringVar(value=str(self.cfg["samplerate"]))
        ttk.Combobox(left, textvariable=self.fs_var, values=["48000", "44100", "96000"], width=10,
                     state="readonly").grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Label(left, text="Mode").grid(row=r, column=0, sticky="w")
        self.mode_var = tk.StringVar(value=self.cfg["mode"])
        ttk.Combobox(left, textvariable=self.mode_var, values=["USB", "LSB"], width=10,
                     state="readonly").grid(row=r, column=1, sticky="w")
        r += 1
        self.vars = {}
        for key, label, _typ in FIELDS:
            ttk.Label(left, text=label).grid(row=r, column=0, sticky="w")
            v = tk.StringVar(value=str(self.cfg.get(key, DEFAULTS.get(key, ""))))
            ttk.Entry(left, textvariable=v, width=22).grid(row=r, column=1, sticky="w")
            self.vars[key] = v
            r += 1
        self.pred_var = tk.BooleanVar(value=bool(self.cfg.get("show_pred", True)))
        ttk.Checkbutton(left, text="Show predicted Doppler curves", variable=self.pred_var).grid(
            row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.pred_beam_var = tk.BooleanVar(value=bool(self.cfg.get("pred_beam_filter", False)))
        ttk.Checkbutton(left, text="Filter predictions by antenna beam (−6 dB)",
                        variable=self.pred_beam_var).grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.zone_var = tk.BooleanVar(value=bool(self.cfg.get("zone_only", True)))
        ttk.Checkbutton(left, text="Restrict matching to the GRAVES scan zone",
                        variable=self.zone_var).grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.pings_var = tk.BooleanVar(value=bool(self.cfg.get("show_pings", False)))
        ttk.Checkbutton(left, text="Show short pings in the table and waterfall",
                        variable=self.pings_var).grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.rec_var = tk.BooleanVar(value=bool(self.cfg.get("record_wav", False)))
        ttk.Checkbutton(left, text="Record audio to WAV",
                        variable=self.rec_var).grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        ttk.Label(left, text="WAV playback speed").grid(row=r, column=0, sticky="w")
        self.speed_var = tk.StringVar(value=str(self.cfg.get("replay_speed", "4")))
        ttk.Combobox(left, textvariable=self.speed_var, values=["1", "2", "4", "8", "max"], width=10,
                     state="readonly").grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Separator(left).grid(row=r, column=0, columnspan=3, sticky="we", pady=4)
        r += 1
        ttk.Label(left, text="Space-Track username").grid(row=r, column=0, sticky="w")
        self.st_user = tk.StringVar(value=self.cfg.get("spacetrack_user", ""))
        ttk.Entry(left, textvariable=self.st_user, width=22).grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Label(left, text="Space-Track password").grid(row=r, column=0, sticky="w")
        self.st_pass = tk.StringVar(value="")
        self.st_save = tk.BooleanVar(value=bool(self.cfg.get("spacetrack_save", False)))
        self.st_busy = False
        self.st_edit = self.st_attempt = 0
        self.st_account = self.cfg.get("spacetrack_user") if self.st_save.get() else None
        self.catalog_thread = None
        self.catalog_load_lock = threading.Lock()
        ttk.Entry(left, textvariable=self.st_pass, width=22, show="*").grid(row=r, column=1, sticky="w")
        r += 1
        self.st_save_button = ttk.Checkbutton(left, text="Remember Space-Track password",
                                             variable=self.st_save, command=self.forget_spacetrack_if_disabled)
        self.st_save_button.grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.st_saved_var = tk.StringVar(value="")
        self.st_saved_label = tk.Label(left, textvariable=self.st_saved_var, anchor="w")
        self.st_saved_label.grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.st_button = tk.Button(left, command=lambda: self.connect_spacetrack(force=True))
        self.st_button.grid(row=r, column=0, columnspan=2, sticky="w")
        self.set_spacetrack_status(False)
        self.st_user.trace_add("write", self.spacetrack_edited)
        self.st_pass.trace_add("write", self.spacetrack_edited)
        r += 1
        bf = ttk.Frame(left)
        bf.grid(row=r, column=0, columnspan=3, pady=6, sticky="we")
        self.btn_start = ttk.Button(bf, text="▶ Start", command=self.on_start)
        self.btn_start.pack(side="left", padx=2)
        self.btn_stop = ttk.Button(bf, text="■ Stop", command=self.on_stop, state="disabled")
        self.btn_stop.pack(side="left", padx=2)
        ttk.Button(bf, text="Apply", command=self.on_apply).pack(side="left", padx=2)
        ttk.Button(bf, text="Update TLEs", command=lambda: self.update_catalog(True)).pack(side="left", padx=2)
        r += 1
        bf2 = ttk.Frame(left)
        bf2.grid(row=r, column=0, columnspan=3, pady=2, sticky="we")
        self.btn_replay = ttk.Button(bf2, text="Play WAV…", command=self.on_replay)
        self.btn_replay.pack(side="left", padx=2)
        ttk.Button(bf2, text="Reset learned offset", command=self.reset_offset).pack(side="left", padx=2)
        r += 1
        self.iss_windows = None
        self.iss_key = None
        self.iss_refresh_at = 0.0
        self.iss_busy = False
        self.info_var = tk.StringVar(value="")
        ttk.Label(left, textvariable=self.info_var, justify="left", wraplength=min(390, width // 2 - 25)).grid(
            row=r, column=0, columnspan=3, sticky="w")
        r += 1
        ttk.Button(left, text="Open log folder", command=self.open_logs).grid(row=r, column=0, sticky="w")
        top = ttk.Frame(right)
        right.add(top, weight=3)
        self.fig = Figure(figsize=(10, 5.5), dpi=100, facecolor="#111")
        self.ax = self.fig.add_subplot(111)
        self.ax.set_facecolor("#000")
        self.fig.subplots_adjust(left=0.06, right=0.99, top=0.95, bottom=0.09)
        app = self

        class WaterfallCanvas(FigureCanvasTkAgg):
            def draw(canvas):
                if app.window_is_moving():
                    if not app.closing and getattr(canvas, "_deferred_draw", None) is None:
                        def redraw():
                            canvas._deferred_draw = None
                            canvas.draw_idle()
                        canvas._deferred_draw = canvas.get_tk_widget().after(250, redraw)
                    return
                super().draw()

            def resize(canvas, event):
                widget = canvas.get_tk_widget()
                pending = getattr(canvas, "_pending_resize", None)
                if pending is not None:
                    widget.after_cancel(pending)

                def apply_resize():
                    canvas._pending_resize = None
                    if app.window_is_moving():
                        if not app.closing:
                            canvas._pending_resize = widget.after(250, apply_resize)
                        return
                    super(WaterfallCanvas, canvas).resize(event)

                canvas._pending_resize = widget.after(180, apply_resize)

        self.canvas = WaterfallCanvas(self.fig, master=top)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.im = None
        self.overlay = []

        # --- tablo + detay + log ---
        bottom = ttk.Panedwindow(right, orient="horizontal")
        right.add(bottom, weight=2)
        tf = ttk.Frame(bottom)
        bottom.add(tf, weight=3)
        cols = ("id", "utc", "durum", "aday", "norad", "rms", "alt", "hiz", "azel", "graves", "snr", "rcs", "alt2")
        heads = ("#", "Start UTC", "Status", "Best candidate", "NORAD", "RMS Hz", "Alt. km",
                 "Speed km/s", "Receiver az/el", "GRAVES az/el/sector", "SNR dB", "σ m²", "Other candidates")
        widths = (40, 80, 85, 190, 60, 60, 60, 60, 100, 120, 55, 70, 260)
        self.tree = ttk.Treeview(tf, columns=cols, show="headings", height=12)
        for c, h, w in zip(cols, heads, widths):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=w, anchor="w", stretch=(c in ("aday", "alt2")))
        vertical = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        horizontal = ttk.Scrollbar(tf, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        tf.columnconfigure(0, weight=1)
        tf.rowconfigure(0, weight=1)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        for st, col in STATUS_COLORS.items():
            self.tree.tag_configure(st, background=col if st not in ("TRACKING",) else "#f0f0f0")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_detail())
        df = ttk.Notebook(bottom)
        bottom.add(df, weight=2)
        detail_panel = ttk.Frame(df)
        self.detail = tk.Text(detail_panel, wrap="word", font=MONO_FONT, width=48)
        detail_scroll = ttk.Scrollbar(detail_panel, orient="vertical", command=self.detail.yview)
        self.detail.configure(yscrollcommand=detail_scroll.set)
        detail_scroll.pack(side="right", fill="y")
        self.detail.pack(side="left", fill="both", expand=True)
        self.logtxt = tk.Text(df, wrap="word", font=MONO_FONT)
        df.add(detail_panel, text="Details")
        df.add(self.logtxt, text="Log")
        self.selected_id = None

        self.refresh_devices()
        self.rot_stop = threading.Event()
        self.rot_thread = None
        self.rot_retry = None
        self.update_catalog(False)
        self.probe_saved_spacetrack()
        if self.st_save.get() and self.st_user.get().strip():
            self.connect_spacetrack()
        self.root.after(500, self.refresh_plot)
        self.root.after(1000, self.refresh_table)
        self.root.after(200, self.pump)
    def log(self, msg):
        self.logq.put(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")

    def pump(self):
        if self.window_is_moving():
            self.root.after(300, self.pump)
            return
        try:
            for _ in range(100):
                m = self.logq.get_nowait()
                self.logtxt.insert("end", m + "\n")
                self.logtxt.see("end")
        except queue.Empty:
            pass
        try:
            for _ in range(100):
                ev, val = self.engine.events.get_nowait()
                if ev == "calib":
                    self.cfg["calib_K"] = val
                    save_config(self.cfg)
                elif ev == "offset":
                    self.cfg["learned_offset"] = val
                    save_config(self.cfg)
                elif ev == "st_saved":
                    self.show_saved_spacetrack(val)
                elif ev == "spacetrack":
                    user, connected, saved = val
                    if saved:
                        self.show_saved_spacetrack(True)
                    self.st_busy = False
                    self.st_save_button.configure(state="normal")
                    same = self.st_user.get().strip() == user and self.st_edit == self.st_attempt
                    self.set_spacetrack_status(connected and same)
                    if saved:
                        self.st_account = user
                    if connected and same:
                        self.cfg["spacetrack_user"] = user
                        self.cfg["spacetrack_save"] = saved
                        save_config(self.cfg)
                elif ev == "iss_windows":
                    self.iss_busy = False
                    key, windows = val
                    if key == self.iss_key:
                        self.iss_windows = windows
                    else:
                        self.iss_refresh_at = 0.0
                elif ev == "rotator":
                    source, az = val
                    if source is self.rot_stop and not source.is_set():
                        self.cfg["ant_az"] = az
                        self.engine.set_cfg(self.cfg)
                        self.vars["ant_az"].set(f"{az:.0f}")
                elif ev == "replay_done":
                    self.log("Playback finished. Results are in the table. Press Stop before starting another session.")
        except queue.Empty:
            pass
        self.update_info()
        self.root.after(300, self.pump)

    def refresh_iss_windows(self):
        cat = self.engine.catalog
        geo = self.engine.geo
        key = (cat.version, geo)
        now = time.time()
        if key != self.iss_key:
            self.iss_windows = None
            self.iss_key = key
            self.iss_refresh_at = 0.0
        if not self.iss_busy and geo is not None and now >= self.iss_refresh_at:
            self.iss_busy = True
            self.iss_refresh_at = now + 60.0

            def work():
                result = None
                try:
                    with cat.lock:
                        idx = np.flatnonzero(cat.norad == 25544)
                        satellite = cat.subset(idx[:1]) if len(idx) else None
                    if satellite is not None:
                        result = iss_pass_windows(satellite, geo, now)
                except Exception as exc:
                    self.log(f"ISS prediction failed: {exc}")
                finally:
                    self.engine.events.put(("iss_windows", (key, result)))

            threading.Thread(target=work, daemon=True).start()
        if self.iss_windows is None:
            status = "Calculating…" if self.iss_busy else "Unavailable (check ISS TLE)"
            return [f"ISS local pass: {status}", f"ISS GRAVES echo window: {status}"]
        local, echo = self.iss_windows
        return [f"ISS local pass: {format_iss_window(local, now)}",
                f"ISS GRAVES echo window: {format_iss_window(echo, now)}"]

    def update_info(self):
        e = self.engine
        cat = e.catalog
        k = self.cfg.get("calib_K")
        s = [f"Catalog: {len(cat)} objects" +
             (f" (loaded {datetime.fromtimestamp(cat.loaded_at).strftime('%d.%m %H:%M')})" if cat.loaded_at else "")]
        if e.geo:
            s.append(f"Station: {e.geo.rx_lat:.4f}, {e.geo.rx_lon:.4f}")
        try:
            off = float(self.vars["ref_err_10mhz_hz"].get()) * 14.305
            s.append(f"143 MHz correction: {off:+.1f} Hz")
        except ValueError:
            pass
        lo = self.cfg.get("learned_offset")
        s.append(f"Learned offset: {'%+.1f Hz' % lo if lo is not None else 'pending a clear match on a long track'}")
        s.append(f"RCS calibration (ISS): {'K=%.1f dB' % k if k is not None else 'unavailable'}")
        if e.running:
            if e.spec is not None and not e.spec.ready:
                s.append("Learning the noise floor…")
            s.append(f"{'WAV PLAYBACK  ' if e.replaying else ''}Meteor: {e.tracker.meteors}   "
                     f"Short pings: {e.tracker.pings}   Active tracks: {len(e.tracker.active)}   "
                     f"Impulse frames: {e.impulses}   Overruns: {e.overflows}")
        mv = e.meteor_view
        if mv is not None:
            if mv[0] < METEOR_MIN_COMMON_EL_DEG:
                s.append(f"Meteor geometry: at 100 km the best common elevation is {mv[0]:+.1f}° "
                         f"(GRAVES side {mv[1]:+.1f}°, beam {GRAVES_EL[0]:.0f}–{GRAVES_EL[1]:.0f}°). "
                         f"GRAVES meteor echoes are unlikely at this station.")
            else:
                s.append(f"Meteor geometry: common view at 100 km, best elevation {mv[0]:+.1f}° "
                         f"(GRAVES side {mv[1]:+.1f}°).")
        mi = e.moon_info
        if mi:
            s.append(f"Moon: {'visible' if mi['visible'] else 'below horizon'} (GRAVES el {mi['el_tx']:.0f}°, "
                     f"receiver el {mi['el_rx']:.0f}°), Doppler {mi['fd']:+.0f} Hz")
        s.extend(self.refresh_iss_windows())
        info = "\n".join(s)
        if self.info_var.get() != info:
            self.info_var.set(info)

    def choose_hostapi(self):
        self.api_fallback = False
        self.refresh_devices()

    def refresh_devices(self):
        """List audio inputs. With a host API selected, only that API's inputs are shown, so on
        Windows the MME, DirectSound, WASAPI and WDM-KS copies of one device appear once."""
        try:
            import sounddevice as sd
            devs = sd.query_devices()
            apis = [a["name"] for a in sd.query_hostapis()]
            used = sorted({apis[d["hostapi"]] for d in devs if d["max_input_channels"] > 0})
            self.api_cb["values"] = [ALL_HOSTAPIS] + used
            want_api = self.api_var.get() or DEFAULT_HOSTAPI
            if want_api != ALL_HOSTAPIS and want_api not in used:
                # Show something usable now, but keep the saved choice (see read_form).
                want_api = DEFAULT_HOSTAPI if DEFAULT_HOSTAPI in used else ALL_HOSTAPIS
                self.api_var.set(want_api)
                self.api_fallback = True
            self.dev_list = [(i, f"{i}: {d['name']} [{apis[d['hostapi']]}]")
                             for i, d in enumerate(devs) if d["max_input_channels"] > 0
                             and (want_api == ALL_HOSTAPIS or apis[d["hostapi"]] == want_api)]
        except Exception as e:
            self.dev_list = []
            hint = "" if IS_WIN else " (on Linux, install PortAudio: sudo apt install libportaudio2)"
            self.log(f"Could not list audio inputs: {e}{hint}")
        self.dev_cb["values"] = [x[1] for x in self.dev_list]
        want = self.cfg.get("device", "")
        for i, lbl in self.dev_list:
            if want and lbl.split(": ", 1)[-1] == want.split(": ", 1)[-1]:
                self.dev_var.set(lbl)
                break
        else:
            for i, lbl in self.dev_list:
                if "USB Audio CODEC" in lbl or "IC-705" in lbl.upper():
                    self.dev_var.set(lbl)
                    break

    def read_form(self):
        cfg = dict(self.cfg)
        for key, label, typ in FIELDS:
            raw = self.vars[key].get().strip()
            try:
                cfg[key] = typ(raw) if typ is not str else raw
            except ValueError:
                raise ValueError(f"'{label}' is invalid: {raw}")
        locator_to_latlon(cfg["locator"])
        cfg["samplerate"] = int(self.fs_var.get())
        cfg["mode"] = self.mode_var.get()
        cfg["show_pred"] = bool(self.pred_var.get())
        cfg["pred_beam_filter"] = bool(self.pred_beam_var.get())
        if any(not 0 <= cfg[key] <= 180 for key in ("pred_beam_h", "pred_beam_v")):
            raise ValueError("Overlay beamwidths must be between 0 and 180 degrees")
        cfg["zone_only"] = bool(self.zone_var.get())
        cfg["show_pings"] = bool(self.pings_var.get())
        cfg["record_wav"] = bool(self.rec_var.get())
        cfg["replay_speed"] = self.speed_var.get()
        # A device or host API missing right now (radio unplugged, driver not ready) must not
        # overwrite the saved choice.
        cfg["device"] = self.dev_var.get() or self.cfg.get("device", "")
        cfg["hostapi"] = (self.cfg.get("hostapi", DEFAULT_HOSTAPI) if self.api_fallback
                          else self.api_var.get())
        cfg["spacetrack_user"] = self.st_user.get().strip()
        cfg["spacetrack_save"] = self.st_save.get()
        if cfg["audio_hi"] <= cfg["audio_lo"] + 200:
            raise ValueError("Audio bandwidth is too narrow")
        return cfg

    def on_apply(self):
        from tkinter import messagebox
        try:
            new = self.read_form()
        except ValueError as e:
            messagebox.showerror("Settings error", str(e))
            return
        if self.engine.running:
            changed = [k for k in new if new.get(k) != self.cfg.get(k) and k not in LIVE_KEYS
                       and k not in ("device", "show_pred", "rotator_port", "rotator_baud", "spacetrack_user", "spacetrack_save")]
            if changed:
                self.log("Restart reception to apply these receiver and audio settings: " + ", ".join(changed))
                for k in changed:
                    new[k] = self.cfg[k]
        self.cfg = new
        self.engine.set_cfg(self.cfg)
        save_config(self.cfg)
        self.restart_rotator()
        self.log("Settings applied")

    def on_start(self):
        from tkinter import messagebox
        try:
            self.cfg = self.read_form()
        except ValueError as e:
            messagebox.showerror("Settings error", str(e))
            return
        sel = self.dev_var.get()
        idx = next((i for i, lbl in self.dev_list if lbl == sel), None)
        if idx is None:
            messagebox.showerror("Audio input", "Select an audio input first")
            return
        if len(self.engine.catalog) == 0:
            if not messagebox.askyesno("Catalog empty", "The TLE catalog has not loaded. Start anyway?"):
                return
        save_config(self.cfg)
        try:
            self.engine.start(self.cfg, idx)
        except Exception as e:
            tip = ("Try the receiver's audio input under MME or WASAPI at 48000 Hz." if IS_WIN else
                   "Try the receiver's input under ALSA (for example 'USB Audio CODEC') at 48000 Hz, "
                   "and check that your user is in the 'audio' group.")
            messagebox.showerror("Could not start", f"{e}\n\n{tip}")
            return
        self.im = None
        self.btn_start.configure(state="disabled")
        self.btn_replay.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.restart_rotator()

    def on_replay(self):
        from tkinter import messagebox, filedialog
        try:
            self.cfg = self.read_form()
        except ValueError as e:
            messagebox.showerror("Settings error", str(e))
            return
        path = filedialog.askopenfilename(title="Select recording", initialdir=str(LOG_DIR),
                                          filetypes=[("WAV", "*.wav"), ("All files", "*.*")])
        if not path:
            return
        save_config(self.cfg)
        try:
            self.engine.start_replay(self.cfg, path, self.cfg.get("replay_speed", "4"))
        except Exception as e:
            messagebox.showerror("Could not play recording", str(e))
            return
        self.im = None
        self.btn_start.configure(state="disabled")
        self.btn_replay.configure(state="disabled")
        self.btn_stop.configure(state="normal")

    def reset_offset(self):
        self.cfg["learned_offset"] = None
        self.engine._off_hist = []
        with self.engine.lock:
            self.engine.cfg["learned_offset"] = None
        save_config(self.cfg)
        self.log("Learned offset reset")

    def on_stop(self):
        if self.stop_thread is not None and self.stop_thread.is_alive():
            return
        self.btn_stop.configure(state="disabled")
        self.stop_thread = threading.Thread(target=self.engine.stop, daemon=True)
        self.stop_thread.start()
        self.root.after(100, self.finish_stop)

    def finish_stop(self):
        if self.stop_thread.is_alive():
            self.root.after(100, self.finish_stop)
        elif self.closing:
            self.root.destroy()
        else:
            self.btn_start.configure(state="normal")
            self.btn_replay.configure(state="normal")

    def on_close(self):
        if self.closing:
            return
        self.closing = True
        try:
            self.cfg.update(self.read_form())
        except ValueError:
            pass
        save_config(self.cfg)
        self.rot_stop.set()
        if self.stop_thread is not None and self.stop_thread.is_alive():
            return
        if self.engine.running:
            self.on_stop()
        else:
            self.root.destroy()

    def open_logs(self):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        try:
            open_folder(LOG_DIR)
        except Exception as e:
            self.log(f"Log folder: {LOG_DIR} ({e})")

    def spacetrack_edited(self, *_):
        self.st_edit += 1
        if not self.st_busy:
            self.set_spacetrack_status(False)

    def set_spacetrack_status(self, connected, checking=False):
        label = "Connecting…" if checking else ("Connected" if connected else "Not connected")
        color = "#725000" if checking else ("#176b36" if connected else "#a12424")
        self.st_button.configure(text=f"Space-Track: {label}", background=color,
                                 foreground="white", activebackground=color,
                                 activeforeground="white", disabledforeground="white",
                                 state="disabled" if checking or self.st_busy else "normal")

    def show_saved_spacetrack(self, state):
        """state: True saved, False not saved, None store unavailable or not used."""
        store = "Windows Credential Manager" if IS_WIN else "system keyring"
        if state is True:
            self.st_saved_var.set(f"✓ Password saved in {store} (the field stays empty)")
            self.st_saved_label.configure(fg="#176b36")
        elif state is False:
            self.st_saved_var.set(f"No saved password in {store}")
            self.st_saved_label.configure(fg="#a12424")
        else:
            self.st_saved_var.set("")

    def probe_saved_spacetrack(self):
        user = self.st_user.get().strip()
        if not (self.st_save.get() and user):
            self.show_saved_spacetrack(None)
            return

        def probe():
            try:
                found = spacetrack_vault().get_password("GravesSatID.SpaceTrack", user) is not None
                self.log(f"Space-Track: saved password {'found' if found else 'not found'} for {user} "
                         f"in the system credential store")
            except Exception:
                found = None
                self.log("Space-Track: system credential store unavailable; the password cannot be remembered")
            self.engine.events.put(("st_saved", found))
        threading.Thread(target=probe, daemon=True).start()

    def forget_spacetrack_if_disabled(self):
        if self.st_save.get():
            return
        user = self.st_account or self.cfg.get("spacetrack_user") or self.st_user.get().strip()
        self.cfg["spacetrack_save"] = False
        save_config(self.cfg)
        self.show_saved_spacetrack(None)
        if not user:
            return

        def forget():
            try:
                vault = spacetrack_vault()
                if vault.get_password("GravesSatID.SpaceTrack", user) is not None:
                    vault.delete_password("GravesSatID.SpaceTrack", user)
            except Exception:
                self.log("Space-Track: could not remove the saved password from the system credential store")
        threading.Thread(target=forget, daemon=True).start()

    def connect_spacetrack(self, force=False):
        user, password = self.st_user.get().strip(), self.st_pass.get()
        remember = self.st_save.get()
        if self.st_busy:
            return
        if not user or not (password or remember):
            if force:
                self.log("Space-Track: enter your username and password to connect")
            return
        max_age = float(self.cfg.get("tle_max_age_h", 12))
        self.st_busy = True
        self.st_attempt = self.st_edit
        self.st_save_button.configure(state="disabled")
        self.set_spacetrack_status(False, checking=True)

        def work():
            connected = saved = False
            try:
                secret = password
                vault = None
                if remember:
                    try:
                        vault = spacetrack_vault()
                        if not secret:
                            secret = vault.get_password("GravesSatID.SpaceTrack", user)
                    except Exception:
                        self.log("Space-Track: system credential store unavailable")
                if not secret:
                    self.log("Space-Track: enter a password to connect")
                    return
                self.engine.catalog.update_spacetrack(user, secret, force, max_age, self.log)
                connected = True
                if remember and vault is not None:
                    try:
                        vault.set_password("GravesSatID.SpaceTrack", user, secret)
                        saved = True
                    except Exception:
                        self.log("Space-Track: could not save the password to the system credential store")
                with self.catalog_load_lock:
                    self.engine.catalog.load(log=self.log)
            except Exception:
                self.log("Space-Track: login or catalog download failed")
            finally:
                self.engine.events.put(("spacetrack", (user, connected, saved)))

        threading.Thread(target=work, daemon=True).start()

    def update_catalog(self, force):
        if force:
            self.connect_spacetrack(force=True)
        if self.catalog_thread is not None and self.catalog_thread.is_alive():
            return
        max_age = float(self.cfg.get("tle_max_age_h", 12))

        def work():
            cat = self.engine.catalog
            try:
                self.log("Checking CelesTrak TLEs…")
                cat.update(force=force, max_age_h=max_age, log=self.log)
                with self.catalog_load_lock:
                    cat.load(log=self.log)
            except Exception as e:
                self.log(f"Catalog error: {e}")
        self.catalog_thread = threading.Thread(target=work, daemon=True)
        self.catalog_thread.start()

    def restart_rotator(self):
        self.rot_stop.set()
        if self.rot_thread is not None and self.rot_thread.is_alive():
            if self.rot_retry is None:
                self.rot_retry = self.root.after(100, self.retry_rotator)
            return
        port = str(self.cfg.get("rotator_port", "")).strip()
        if not port:
            return
        self.rot_stop = threading.Event()
        self.rot_thread = threading.Thread(target=self._rot_loop, args=(port, int(self.cfg.get("rotator_baud", 9600)),
                                                                       self.rot_stop), daemon=True)
        self.rot_thread.start()

    def retry_rotator(self):
        self.rot_retry = None
        if not self.closing:
            self.restart_rotator()

    def _rot_loop(self, port, baud, stop):
        try:
            import serial
        except ImportError:
            self.log("Rotator support requires pyserial (pip install pyserial)")
            return
        try:
            ser = serial.Serial(port, baud, timeout=1)
        except Exception as e:
            self.log(f"Could not open rotator port ({port}): {e}")
            return
        self.log(f"Polling rotator: {port}")
        last = None
        while not stop.is_set():
            try:
                ser.reset_input_buffer()
                ser.write(b"C\r")
                line = ser.read_until(b"\r").decode(errors="ignore")
                nums = re.findall(r"\d+", line)
                if nums:
                    az = float(int(nums[0]) % 360)
                    if az != last:
                        last = az
                        self.engine.events.put(("rotator", (stop, az)))
            except Exception as e:
                self.log(f"Rotator polling error: {e}")
                stop.wait(5)
            stop.wait(2.0)
        try:
            ser.close()
        except Exception:
            pass
    def window_configured(self, event):
        if event.widget is self.root:
            self.last_configure = time.monotonic()

    def window_is_moving(self):
        return (self.closing or time.monotonic() - self.last_configure < 0.25
                or self.native_move_size())

    def refresh_plot(self):
        try:
            if not self.window_is_moving():
                self._draw()
        except Exception:
            self.log("Plot error:\n" + traceback.format_exc())
        self.root.after(500, self.refresh_plot)

    def _draw(self):
        e = self.engine
        if not e.running or e.disp is None:
            return
        W = float(self.cfg["waterfall_s"])
        with e.lock:
            img = e.disp.ordered()
            axis = e.dop_axis
            tnow = e.disp.t_last or time.time()
            trs = [(tr.kind, tr.status, np.array(tr.pts if tr.pts else tr.raw), tr.id, tr.best(), tr.par)
                   for tr in e.tracker.all()
                   if tr.t_last > tnow - W and (tr.pts or tr.kind in ("METEOR", "PING"))]
            preds = list(e.preds) if self.cfg.get("show_pred") else []
            mi = e.moon_info
        if self.im is None:
            self.ax.clear()
            self.im = self.ax.imshow(img, aspect="auto", origin="lower", cmap="viridis",
                                     extent=[axis[0], axis[-1], -W, 0], vmin=0, vmax=25,
                                     interpolation="nearest")
            self.ax.set_xlabel("Doppler (Hz, relative to 143.050 MHz)", color="w")
            self.ax.set_ylabel("Time (s, now = 0)", color="w")
            self.ax.tick_params(colors="w")
            self.ax.set_xlim(axis[0], axis[-1])
            self.ax.set_ylim(-W, 0)
        else:
            self.im.set_data(img)
        for a in self.overlay:
            try:
                a.remove()
            except Exception:
                pass
        self.overlay = []
        ax = self.ax
        for p in preds:
            y = p["t"] - tnow
            ln, = ax.plot(p["fd"], y, ls="--", lw=0.8, color="w", alpha=0.45)
            self.overlay.append(ln)
            fin = np.nonzero(np.isfinite(p["fd"]) & (p["fd"] > axis[0]) & (p["fd"] < axis[-1]))[0]
            if len(fin):
                k = fin[-1]
                self.overlay.append(ax.text(p["fd"][k], y[k], " " + p["name"][:18], color="w",
                                            alpha=0.6, fontsize=7, va="bottom"))
        if mi and mi.get("visible"):
            self.overlay.append(ax.axvline(mi["fd"], color=STATUS_COLORS["MOON"], lw=0.8, ls=":", alpha=0.8))
            self.overlay.append(ax.text(mi["fd"], -W * 0.98, " AY", color=STATUS_COLORS["MOON"], fontsize=8))
        show_pings = bool(self.cfg.get("show_pings"))
        for kind, status, pts, tid, best, par in trs:
            col = STATUS_COLORS.get(status, "#ffffff")
            if kind in ("METEOR", "PING"):
                self.overlay.append(ax.scatter(pts[:, 1], pts[:, 0] - tnow, s=8, c=col,
                                               marker="x" if kind == "METEOR" else "+", alpha=0.6))
                continue
            if status not in LABELLED and par is None:
                self.overlay += ax.plot(pts[:, 1], pts[:, 0] - tnow, ".", ms=2, color="#bbbbbb", alpha=0.7)
                if not show_pings or status != "SHORT":
                    continue
                lbl = f"#{tid} ping" + (f" ({best['name'][:16]}?)" if best is not None else "")
                self.overlay.append(ax.text(pts[-1, 1], pts[-1, 0] - tnow, " " + lbl, color="#bbbbbb",
                                            fontsize=7, va="top"))
                continue
            self.overlay += ax.plot(pts[:, 1], pts[:, 0] - tnow, ".", ms=3, color=col)
            if best is not None:
                lbl = f"#{tid} {best['name'][:20]}" + ("?" if status == "POSSIBLE" else "")
            elif par is not None:
                lbl = f"#{tid} ∥#{par[0]} {par[1]:+.0f}Hz"
            else:
                lbl = f"#{tid} {status}"
            self.overlay.append(ax.text(pts[-1, 1], pts[-1, 0] - tnow, " " + lbl, color=col,
                                        fontsize=8, fontweight="bold", va="top"))
        ax.set_title(f"GRAVES echoes — {utc_str(tnow)} UTC", color="w", fontsize=10)
        self.canvas.draw_idle()

    def refresh_table(self):
        try:
            if not self.window_is_moving():
                self._table()
        except Exception:
            self.log("Table error:\n" + traceback.format_exc())
        self.root.after(1000, self.refresh_table)

    def _table(self):
        e = self.engine
        with e.lock:
            show_pings = bool(self.cfg.get("show_pings"))
            trs = [tr for tr in e.tracker.all() if tr.kind not in ("METEOR", "PING") and (tr.confirmed or tr.kind == "MOON")
                   and (show_pings or tr.status not in ("SHORT", "TRACKING"))]
            self.tracks_by_id = {tr.id: tr for tr in e.tracker.all()}
        trs = sorted(trs, key=lambda x: -x.t0)[:150]
        existing = set(self.tree.get_children())
        keep = set()
        for tr in trs:
            iid = str(tr.id)
            keep.add(iid)
            b = tr.best()
            status = tr.status
            if b is None and tr.par is not None:
                other = self.tracks_by_id.get(tr.par[0])
                if other is not None and other.best() is not None:
                    status = "PARALLEL"
                    b = other.best()
            alts = ""
            if tr.result:
                if tr.result.get("cands"):
                    alts = ", ".join(f"{c['name'][:16]}({c['rms']:.0f})" for c in tr.result["cands"][1:4])
                elif tr.result.get("near"):
                    alts = "nearest: " + ", ".join(f"{c['name'][:16]}({c['rms']:.0f})" for c in tr.result["near"][:3])
            if b:
                sig = f"{b['rcs_est']:.2g}" if b["rcs_est"] is not None else f"[{b['rcs_cat']:.2g}]"
                nm = b["name"] + ("?" if status in ("POSSIBLE", "SHORT") else "")
                vals = (tr.id, utc_str(tr.t0), status, nm, b["norad"], f"{b['rms']:.1f}",
                        f"{b['alt_km']:.0f}", f"{b['speed_kms']:.2f}", f"{b['az_rx']:.0f}/{b['el_rx']:.0f}",
                        f"{b['az_tx']:.0f}/{b['el_tx']:.0f}/{b['sector'] or '-'}", f"{tr.peak:.0f}", sig, alts)
            else:
                vals = (tr.id, utc_str(tr.t0), status, "UNKNOWN" if status == "UNKNOWN" else "",
                        "", "", "", "", "", "", f"{tr.peak:.0f}", "", alts)
            tag = status if status in STATUS_COLORS else "TRACKING"
            if iid in existing:
                self.tree.item(iid, values=vals, tags=(tag,))
            else:
                self.tree.insert("", 0, iid=iid, values=vals, tags=(tag,))
        for iid in existing - keep:
            self.tree.delete(iid)
        if self.selected_id is not None:
            self.show_detail(refresh_only=True)

    def show_detail(self, refresh_only=False):
        sel = self.tree.selection()
        if sel and not refresh_only:
            self.selected_id = int(sel[0])
        tr = getattr(self, "tracks_by_id", {}).get(self.selected_id)
        if tr is None:
            return
        with self.engine.lock:
            txt = describe_track(tr, self.tracks_by_id)
        if self.detail.get("1.0", "end-1c") != txt:
            top = self.detail.yview()[0] if refresh_only else 0.0
            self.detail.delete("1.0", "end")
            self.detail.insert("1.0", txt)
            self.detail.yview_moveto(top)

    def run(self):
        self.root.mainloop()


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
def _synth_catalog(rng, n=4000):
    t_ref = time.time()
    jd, fr = unix_to_jdfr([t_ref])
    epoch = float(jd[0] + fr[0] - 2433281.5)
    mu = 398600.4418
    sats, names, norads = [], [], []
    for k in range(n):
        alt = rng.uniform(300, 1300)
        a = R_EARTH + alt
        nn = math.sqrt(mu / a ** 3) * 60.0
        s = Satrec()
        s.sgp4init(WGS72, "i", 90000 + k, epoch, 0.0, 0.0, 0.0, rng.uniform(0, 0.002),
                   rng.uniform(0, 2 * math.pi), math.radians(rng.uniform(40, 100)),
                   rng.uniform(0, 2 * math.pi), nn, rng.uniform(0, 2 * math.pi))
        sats.append(s)
        names.append(f"TEST-{k:04d}")
        norads.append(90000 + k)
    cat = Catalog()
    cat._set(names, ["PAY"] * n, ["estimate"] * n, sats, norads, [1.0] * n)
    return cat, t_ref


def _synth_audio(rng, fs, dur, t0, tg, fdj, dial, radio_err_hz=7.0):
    """Generate filtered noise, impulses, and a fixed carrier,
    with intermittent main and parallel echoes to mimic GRAVES scanning."""
    n = int(dur * fs)
    tt = np.arange(n) / fs
    f_aud = np.interp(t0 + tt, tg, fdj) + F0_HZ + radio_err_hz - dial
    phase = 2 * np.pi * np.cumsum(f_aud) / fs
    gate = ((tt % 6.5) < 2.5).astype(float)
    gate2 = (((tt % 6.5) > 3.0) & ((tt % 6.5) < 5.0)).astype(float)
    sig = 0.006 * gate * np.sin(phase) + 0.004 * gate2 * np.sin(phase - 2 * np.pi * 45.0 * tt)
    w = rng.normal(0, 1.0, n)
    W = np.fft.rfft(w)
    f = np.fft.rfftfreq(n, 1 / fs)
    resp = np.where((f > 350) & (f < 2900), 1.0, 0.056)
    resp *= 1.0 + 0.3 * np.sin(f / 300.0)
    noise = np.fft.irfft(W * resp, n) * 0.05
    x = sig + noise + 0.004 * np.sin(2 * np.pi * 2700 * tt)
    for tc in rng.uniform(0, dur, int(dur * 2)):
        i = int(tc * fs)
        L = int(fs * rng.uniform(0.002, 0.02))
        x[i:i + L] += rng.normal(0, 0.6, len(x[i:i + L]))
    for tc in rng.uniform(5, dur - 2, 12):
        m = (tt > tc) & (tt < tc + rng.uniform(0.1, 0.5))
        x[m] += 0.03 * np.sin(2 * np.pi * rng.uniform(400, 2800) * tt[m])
    return x.astype(np.float32)


def _find_target(cat, geo, t_ref, dur):
    for t0 in np.arange(t_ref, t_ref + 6 * 3600, 60.0):
        tg = t0 + np.arange(0, dur + 1, 1.0)
        r, v, ok = propagate(cat.sa, tg)
        fd, _, _ = bistatic_doppler(r, v, geo)
        az_t, el_t, _ = az_el(r, geo.tx, geo.Mtx)
        _, el_r, _ = az_el(r, geo.rx, geo.Mrx)
        zone = ok & (el_t > 16) & (el_t < 39) & (az_t > 92) & (az_t < 268) & (el_r > 3) & \
            (fd > -1100) & (fd < 1300)
        full = np.nonzero(zone.all(axis=1))[0]
        if len(full):
            j = int(full[np.argmax(np.ptp(fd[full], axis=1))])
            return j, t0, tg, fd[j]
    return None


def _evaluate(eng, target_norad, label):
    trs = [tr for tr in eng.tracker.all() if tr.kind == "SAT" and tr.confirmed]
    by_id = {tr.id: tr for tr in eng.tracker.all()}
    ok_found = False
    false_lab = []
    for tr in trs:
        b = tr.best()
        hit = b is not None and b["norad"] == target_norad
        if tr.status == "MATCHED" and hit:
            ok_found = True
        if tr.status in ("MATCHED", "AMBIGUOUS", "POSSIBLE", "UNKNOWN") and not hit:
            false_lab.append(tr)
    print(f"\n===== {label} =====")
    for tr in trs:
        if tr.status in LABELLED or tr.par:
            print(describe_track(tr, by_id).split("\n")[0])
            b = tr.best()
            if b:
                print(f"   -> {b['name']} [{b['norad']}] RMS {b['rms']:.1f} Hz offset {b['offset']:+.1f}")
    n_short = sum(1 for tr in trs if tr.status == "SHORT")
    par_ok = any(tr.par and abs(abs(tr.par[1]) - 45.0) < 4.0 for tr in trs)
    print(f"Confirmed tracks: {len(trs)}  SHORT (unlabeled): {n_short}  meteor: {eng.tracker.meteors}  short pings: {eng.tracker.pings}  "
          f"impulse frames: {eng.impulses}  false labels: {len(false_lab)}")
    for tr in false_lab:
        print("   FALSE LABEL:", describe_track(tr, by_id).split("\n")[0])
    return ok_found, par_ok, len(false_lab)


def selftest(locator="KM69", seed=7):
    rng = np.random.default_rng(seed)
    print("Generating synthetic catalog…")
    cat, t_ref = _synth_catalog(rng)
    lat, lon = locator_to_latlon(locator)
    geo = Geometry(lat, lon, 0.9)
    cfg = dict(DEFAULTS)
    dial = F0_HZ - 1500.0
    cfg.update(locator=locator, ant_az=290.0, dial_mhz=dial / 1e6, ref_err_10mhz_hz=0.0)
    dur = 140.0
    tgt = _find_target(cat, geo, t_ref, dur)
    if tgt is None:
        print("No suitable pass within six hours. Try another seed.")
        return 1
    j, t0, tg, fdj = tgt
    print(f"Target: {cat.names[j]} @ {utc_str(t0)} UTC, Doppler {fdj[0]:+.0f} → {fdj[-1]:+.0f} Hz")
    fs = 48000
    x = _synth_audio(rng, fs, dur, t0, tg, fdj, dial)
    eng = Engine(log=lambda m: None)
    eng.catalog = cat
    eng.matcher = Matcher(cat, None)
    eng._setup(cfg, fs)
    blk = int(fs * 0.1)
    ts = time.time()
    for i in range(0, len(x), blk):
        eng.process_block(x[i:i + blk], t0 + i / fs)
    eng.tracker.update(t0 + dur + TRACK_GAP_S + 1, [], cfg["snr_thr_db"])
    print(f"DSP time: {time.time() - ts:.1f} s")
    eng._run_matches(force_all=True)
    ok1, par1, false1 = _evaluate(eng, int(cat.norad[j]), "Direct processing")

    # --- 2) WAV kaydet + oynat ---
    import tempfile
    global LOG_DIR
    old = LOG_DIR
    LOG_DIR = Path(tempfile.mkdtemp())
    try:
        rec = WavRecorder(cfg, fs, log=lambda m: None)
        for i in range(0, len(x), blk):
            rec.write(x[i:i + blk], t0 + i / fs)
        rec.close()
        eng2 = Engine(log=lambda m: None)
        eng2.catalog = cat
        eng2.matcher = Matcher(cat, None)
        cfg2 = dict(cfg)
        cfg2["dial_mhz"] = 143.0
        cfg2["show_pred"] = False
        eng2.start_replay(cfg2, rec.path, "max")
        t_end = time.time() + 120
        done = False
        while time.time() < t_end and not done:
            try:
                ev, _ = eng2.events.get(timeout=1)
                done = ev == "replay_done"
            except queue.Empty:
                pass
        eng2.stop()
        ok2, par2, false2 = _evaluate(eng2, int(cat.norad[j]), "WAV recording and playback")
    finally:
        LOG_DIR = old

    good = ok1 and ok2 and false1 == 0 and false2 == 0
    print("\nRESULT:", "PASS" if good else "FAIL",
          f"| target: {ok1}/{ok2}  parallel track: {par1}/{par2}  false labels: {false1}/{false2}")
    return 0 if good else 2


def main():
    ap = argparse.ArgumentParser(description=APP_TITLE)
    ap.add_argument("--selftest", action="store_true", help="Synthetic end-to-end test")
    ap.add_argument("--locator", default="KM69")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    if a.selftest:
        sys.exit(selftest(a.locator, a.seed))
    App().run()


if __name__ == "__main__":
    main()
