#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GRAVES Uydu Yankı Tanımlayıcı  (graves_sat_id.py)
=================================================

143.050 MHz çevresini SSB modunda dinleyebilen bir VHF alıcının bilgisayara
aktardığı sesten GRAVES uydu
yansımalarını canlı dinler, şelale üzerinde Doppler izlerini çıkarır ve
TLE kataloğundaki tüm cisimlerin tahmini bistatik Doppler eğrileriyle
karşılaştırarak olası adayları listeler. Eşleşmeyen izler UNKNOWN olarak
gösterilir.

Çalıştırma:
    python graves_sat_id.py              -> Arayüz (Windows / Linux)
    python graves_sat_id.py --selftest   -> Sentetik test (ses kartı gerekmez)

Gereken paketler: numpy sgp4 matplotlib sounddevice requests
İsteğe bağlı:     skyfield (Ay Doppler çizgisi), pyserial (K3NG/GS-232 rotor okuma)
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

VERSION = "1.0"
APP_TITLE = f"GRAVES Uydu Yankı Tanımlayıcı v{VERSION}"

if os.name == "nt":
    APP_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "GravesSatID"
else:
    APP_DIR = Path.home() / ".config" / "GravesSatID"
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
GRAVES_AZ = (90.0, 270.0)                # 4 panel x 45°, doğu-güney-batı
GRAVES_EL = (15.0, 40.0)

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
CALIB_IDS = (25544,)                     # σ kalibrasyonu için referans cisim(ler)

TRACK_GAP_S = 20.0
LONG_SPAN_S = 8.0        # bundan kısa izler 'ping' sayılır, kesin eşleşme verilmez
LONG_MIN_PTS = 16                       # GRAVES taramasındaki boşluklar için
FRAME_HOP_S = 0.25

DEFAULTS = {
    "device": "",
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
    "audio_hi": 3400.0,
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
    "pred_n": 20,
    "spacetrack_user": "",
    "rotator_port": "",
    "rotator_baud": 9600,
    "calib_K": None,
    "tle_max_age_h": 12.0,
    "cfg_ver": 2,
}


def load_config():
    cfg = dict(DEFAULTS)
    try:
        if CONFIG_PATH.exists():
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if int(saved.get("cfg_ver", 1)) < 2:
                # v1 varsayılanları çok gevşekti: bunları yeni varsayılanlarla değiştir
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
        raise ValueError("Locator 4/6/8/10 karakter olmalı")
    if not ("A" <= s[0] <= "R" and "A" <= s[1] <= "R" and s[2].isdigit() and s[3].isdigit()):
        raise ValueError("Geçersiz locator")
    lon = (ord(s[0]) - 65) * 20.0 - 180.0 + int(s[2]) * 2.0
    lat = (ord(s[1]) - 65) * 10.0 - 90.0 + int(s[3]) * 1.0
    dlon, dlat = 2.0, 1.0
    i = 4
    while i < len(s):
        a, b = s[i], s[i + 1]
        if (i // 2) % 2 == 0:          # harf çifti (subsquare)
            if not ("A" <= a <= "X" and "A" <= b <= "X"):
                raise ValueError("Geçersiz locator")
            dlon /= 24.0
            dlat /= 24.0
            lon += (ord(a) - 65) * dlon
            lat += (ord(b) - 65) * dlat
        else:                          # rakam çifti
            if not (a.isdigit() and b.isdigit()):
                raise ValueError("Geçersiz locator")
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
# SGP4 yayılımı (vektörel) ve bistatik Doppler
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
    """SatrecArray'i verilen unix zamanlarında yayar. ECEF r (km), v (km/s), ok maskesi döner."""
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


def graves_sector(az):
    if GRAVES_AZ[0] <= az <= GRAVES_AZ[1]:
        return int(min((az - 90.0) // 45.0, 3)) + 1
    return 0


# --------------------------------------------------------------------------
# Katalog (CelesTrak + isteğe bağlı Space-Track)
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
    def update(self, force=False, st_user="", st_pass="", max_age_h=12.0, log=print):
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
                    log(f"CelesTrak '{g}': veri yok")
                    continue
                p.write_text(r.text, encoding="utf-8")
                log(f"CelesTrak '{g}': {n} cisim indirildi")
            except Exception as e:
                log(f"CelesTrak '{g}' indirilemedi: {e}")
        p = TLE_DIR / "satcat.csv"
        if force or not _fresh(p, 24 * 7):
            try:
                r = requests.get(SATCAT_URL, headers=hdr, timeout=300)
                r.raise_for_status()
                p.write_text(r.text, encoding="utf-8")
                log("CelesTrak SATCAT (RCS) indirildi")
            except Exception as e:
                log(f"SATCAT indirilemedi (RCS tahmini kullanılacak): {e}")
        if st_user and st_pass:
            p = TLE_DIR / "spacetrack.json"
            if force or not _fresh(p, max_age_h):
                try:
                    with requests.Session() as s:
                        r = s.post(ST_LOGIN, data={"identity": st_user, "password": st_pass},
                                   headers=hdr, timeout=60)
                        r.raise_for_status()
                        if "Failed" in r.text:
                            raise RuntimeError("giriş başarısız")
                        r = s.get(ST_QUERY, headers=hdr, timeout=600)
                        r.raise_for_status()
                        data = r.json()
                    p.write_text(json.dumps(data), encoding="utf-8")
                    log(f"Space-Track: {len(data)} cisim indirildi (tam katalog)")
                except Exception as e:
                    log(f"Space-Track indirilemedi: {e}")

    # --- yükleme ---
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
                    log(f"{p.name} okunamadı: {e}")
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
                    log(f"spacetrack.json okunamadı: {e}")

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
                log(f"satcat.csv okunamadı: {e}")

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
                val, src = KNOWN_RCS[nid], "sabit"
            elif "R/B" in up or otype.upper() in ("R/B", "ROCKET BODY"):
                val, src = 8.0, "tahmin(R/B)"
            elif " DEB" in up or otype.upper() in ("DEB", "DEBRIS"):
                val, src = 0.1, "tahmin(DEB)"
            else:
                val, src = 1.0, "tahmin"
            names.append(name)
            types.append(otype)
            rsrc.append(src)
            sats.append(s)
            norads.append(nid)
            rcs.append(val)

        self._set(names, types, rsrc, sats, norads, rcs)
        log(f"Katalog yüklendi: {len(self)} cisim" + ("" if sats else " (indirme yok, eldeki korundu)"))

    def _set(self, names, types, rsrc, sats, norads, rcs):
        if not sats and self.sa is not None:
            return   # indirme başarısızsa eldeki kataloğu koru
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
# Eşleştirici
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
            res["status"] = "İZLENİYOR"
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
            maxoff = max(maxoff, 25.0)     # ofset henüz öğrenilmedi: uzun izlerde geniş ara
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
            fp = fd[:, i0] * (1.0 - fr) + fd[:, i0 + 1] * fr
            for co in carriers:
                rr = f[None, :] - fp - co
                c = np.clip(np.median(rr, axis=1), -maxoff, maxoff)
                e = rr - c[:, None]
                rms = np.sqrt(np.mean(np.minimum(e * e, 2500.0), axis=1))
                inl = np.mean(np.abs(e) <= inl_tol, axis=1)
                sc = rms + 0.8 * abs(d) + 0.05 * np.abs(c)
                sc = np.where(np.isfinite(sc), sc, np.inf)
                b = sc < b_sc
                b_sc[b], b_rms[b], b_dt[b], b_c[b], b_co[b], b_in[b] = sc[b], rms[b], d, c[b], co, inl[b]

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
            # Uzun iz ve hiçbir aday yok -> gerçek UNKNOWN. Kısa iz -> yalnızca 'KISA' (ping).
            res["status"] = "UNKNOWN" if long_tr else "KISA"
            res["near"] = [cand(int(j)) for j in order[:3] if np.isfinite(total[j])]
        else:
            b0 = acc[0]
            unique = len(acc) == 1 or (total[acc[1]] - total[b0]) > max(3.0, 0.5 * total[b0])
            if long_tr:
                res["status"] = "EŞLEŞTİ" if unique else "BELİRSİZ"
            else:
                # kısa ping: yalnızca tek ve çok iyi uyan aday varsa 'OLASI'
                res["status"] = "OLASI" if (unique and b_rms[b0] <= 0.7 * rms_thr) else "KISA"
            res["cands"] = [cand(j) for j in acc[:8]]
        return res

    def predictions(self, t_now, window_s, n_top, cfg):
        """Şelale üzerine çizilecek beklenen Doppler eğrileri."""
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
# Ay Doppler (kalibrasyon referansı) — skyfield varsa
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
            log(f"Ay tahmini devre dışı (skyfield/de421 yok): {e}")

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
# Sinyal işleme: spektrogram, tepe bulma, iz takibi
# --------------------------------------------------------------------------
class Spectrogram:
    """Her bin için kendi gürültü tabanını (zaman ortalaması, sinyalleri hariç tutarak) izler.
    SNR = o bindeki anlık güç / o binin gürültü tabanı. Böylece IC-705 filtre eğrisi,
    filtre dışı sessiz bölge ve sabit taşıyıcılar sahte tespit üretmez."""

    WARMUP = 20            # kare (~5 s) — bu sürede taban oturur, tespit yapılmaz

    def __init__(self, fs, nfft, hop, lo, hi):
        self.fs, self.nfft, self.hop = fs, nfft, hop
        self.win = np.hanning(nfft).astype(np.float64)
        freqs = np.fft.rfftfreq(nfft, 1.0 / fs)
        self.sel = (freqs >= lo) & (freqs <= hi)
        self.freqs = freqs[self.sel]
        self.binw = fs / nfft
        self.buf = np.zeros(0, dtype=np.float64)
        self.t_start = None
        self.nf = None                     # bin başına gürültü tabanı (lineer)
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
            # tıkırtı/darbe: çok sayıda bin aynı anda yüksekse bu kare tespit için kullanılmaz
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
        birdie = (nfdb - local) > 6.0                         # sabit taşıyıcı / kuş
        outband = nfdb < (np.median(nfdb) - 15.0)             # telsiz filtresinin dışı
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


RUN_MAX_GAP_S = 0.6      # aynı "koşu" içinde iki nokta arası en fazla (1 kare kaçırma payı)
RUN_MIN_LEN = 3          # bir koşunun geçerli sayılması için ardışık kare sayısı


class Track:
    """Bir Doppler izi. Gürültü noktalarının zincirlenmesini önlemek için yalnızca
    art arda >= RUN_MIN_LEN karede süren 'koşu'lara ait noktalar geçerli (valid) sayılır."""

    def __init__(self, tid, t, f, s):
        self.id = tid
        self.raw = [(t, f, s)]
        self.run = [(t, f, s)]
        self.pts = []                # geçerli noktalar
        self.slope = 0.0
        self.closed = False
        self.kind = "SAT"
        self.status = "İZLENİYOR"
        self.result = None
        self.last_match_n = 0
        self.finalized = False
        self.par = None
        self.min_peak = 0.0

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
        """Kapılama (gating) için referans nokta: aktif koşu >=2 ise onun sonu, değilse son geçerli nokta."""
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

    def update(self, t, peaks, thr):
        pairs = []
        for ti, tr in enumerate(self.active):
            rt, rf, _ = tr.ref_point()
            gap = t - rt
            pred = rf + tr.slope * gap
            gate = min(10.0 + 3.0 * gap, 60.0)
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
            # geçerli koşusu hiç olmayan iz kısa sürede kapanır; olan iz GRAVES boşlukları için bekler
            limit = TRACK_GAP_S if tr.pts else 1.5
            if t - tr.t_last > limit:
                tr.closed = True
                self.active.remove(tr)
                if not tr.confirmed:
                    if tr.raw_span < 1.5 and tr.peak >= thr + 3.0 and len(tr.raw) >= 2:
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
    """Ham sesi 16-bit WAV'e yazar; yanına başlangıç zamanı ve telsiz ayarlarını içeren .json koyar.
    Bu kayıtlar 'WAV oynat' ile sonradan aynı şekilde analiz edilebilir."""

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
        log(f"Kayıt: {self.path}")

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
                self.log(f"Kayıt kapatıldı: {self.path.name}")


# --------------------------------------------------------------------------
# Motor: ses -> spektrogram -> izler -> eşleştirme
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

    def dial_true_hz(self, cfg=None):
        c = cfg or self.cfg
        return float(c["dial_mhz"]) * 1e6 * (1.0 + float(c["ref_err_10mhz_hz"]) / 10e6)

    # --- başlat / durdur ---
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
        self.log(f"Başladı: {dev['name']} @ {fs} Hz, FFT {nfft} ({fs / nfft:.2f} Hz/bin), "
                 f"Doppler aralığı {self.dop_axis[0]:+.0f}…{self.dop_axis[-1]:+.0f} Hz. "
                 f"İlk ~5 s gürültü tabanı öğreniliyor.")

    def start_replay(self, cfg, path, speed="4"):
        """Kaydedilmiş WAV'i (yanındaki .json ile) canlıymış gibi işler."""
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
            raise ValueError("Yalnızca 16-bit PCM WAV destekleniyor")
        t_start = float(meta.get("t_start", path.stat().st_mtime - wf.getnframes() / fs))
        if "t_start" not in meta:
            self.log("Uyarı: .json yok, başlangıç zamanı dosya tarihinden tahmin edildi (eşleşme bozulabilir)")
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
            with self.lock:                      # kayıt bitti: açık izleri kapat
                self.tracker.update(t_start + total + TRACK_GAP_S + 1.0, [],
                                    float(self.cfg.get("snr_thr_db", 9.0)))
            self.log(f"WAV oynatma bitti: {path.name}")
            self.events.put(("replay_done", str(path)))

        self._start_threads(feeder)
        self.log(f"WAV oynatılıyor: {path.name} ({total:.0f} s, {fs} Hz, hız {speed}x), "
                 f"telsiz {float(cfg['dial_mhz']):.6f} MHz {cfg['mode']}")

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
        # açık izleri kapatıp kaydet
        with self.lock:
            for tr in list(self.tracker.active):
                tr.closed = True
                if tr.confirmed:
                    self.tracker.recent.append(tr)
            self.tracker.active = []
        self._run_matches(force_all=True)
        self.running = False
        self.log("Durduruldu")

    # --- tek bir ses bloğunu işle (canlı ve test ortak) ---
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
        """Ses verisinin zamanı (canlıda ≈ şimdi, WAV oynatmada kaydın zamanı)."""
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
                self.log("İşleme hatası:\n" + traceback.format_exc())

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
                self.log("Eşleştirme hatası:\n" + traceback.format_exc())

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
                self.log(f"Ay hesabı hatası: {e}")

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
                    tr.kind, tr.status = "MOON", "AY"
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
        """Uzun ve net eşleşmelerden telsizin kalan frekans hatasını öğren (medyan)."""
        b = tr.best()
        thr = float(cfg.get("rms_thr_hz", 8.0))
        if tr.status != "EŞLEŞTİ" or b is None or tr.span < 15.0 or b["rms"] > 0.6 * thr:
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
            self.log(f"Öğrenilen frekans ofseti: {new:+.1f} Hz ({len(self._off_hist)} eşleşmeden)")

    def _link_fragments(self, cfg):
        """UNKNOWN kalan kısa parçayı, aynı zaman diliminde eşleşmiş bir izin cismine yakınsa ona bağla."""
        thr = float(cfg.get("rms_thr_hz", 10.0))
        with self.lock:
            trs = [tr for tr in self.tracker.all() if tr.kind == "SAT" and tr.result]
            matched = [(tr, tr.best()) for tr in trs if tr.status == "EŞLEŞTİ" and tr.best()]
            for tr in trs:
                if tr.status not in ("UNKNOWN", "KISA"):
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
                        tr.status = "PARÇA"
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
            alts = "yakın(eşleşmeyen): " + "; ".join(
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
            if (tr.status == "EŞLEŞTİ" and best["norad"] in CALIB_IDS
                    and not best["rcs_src"].startswith("tahmin")):
                k_new = best["sigma_index_db"] - 10 * math.log10(best["rcs_cat"])
                with self.lock:
                    k_old = self.cfg.get("calib_K")
                    k = k_new if k_old is None else 0.7 * float(k_old) + 0.3 * k_new
                    self.cfg["calib_K"] = k
                self.events.put(("calib", k))
                self.log(f"σ kalibrasyonu güncellendi ({best['name']}): K = {k:.1f} dB")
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
            self.log(f"CSV yazılamadı: {e}")
        self.events.put(("final", tr.id))


# --------------------------------------------------------------------------
# Detay metni (GUI ve self-test ortak)
# --------------------------------------------------------------------------
def describe_track(tr, tracks_by_id=None):
    r = tr.result or {}
    m = r.get("meas") or Matcher.measure(np.array(tr.pts))
    lines = [f"İz #{tr.id}   {utc_str(tr.t0)}–{utc_str(tr.t_last)} UTC   ({tr.span:.0f} s, {tr.n} nokta)   "
             f"Durum: {tr.status}" + ("   [kapandı]" if tr.closed else "   [devam ediyor]"),
             f"Ölçüm: f_orta={m['f_mid']:+.1f} Hz   eğim={m['slope']:+.2f} Hz/s   tepe SNR={tr.peak:.1f} dB   "
             f"d(Rt+Rr)/dt={m['rr_sum_kms']:+.2f} km/s"
             + (f"   sıfır geçişi {utc_str(m['zero_cross'])}" if m.get("zero_cross") else "")]
    if tr.par:
        other = tracks_by_id.get(tr.par[0]) if tracks_by_id else None
        nm = ""
        if other is not None and other.best():
            nm = f" → {other.best()['name']} [{other.best()['norad']}]"
        lines.append(f"PARALEL İZ: #{tr.par[0]} ile aynı şekil, Δf = {tr.par[1]:+.1f} Hz{nm}  "
                     f"(aynı cisim farklı GRAVES taşıyıcısı olabilir — Δf'yi 'Taşıyıcı ofsetleri'ne ekleyin)")
    if r.get("fragment_of"):
        lines.append(f"PARÇA: Aynı geçişin #{r['fragment_of']} numaralı izinin parçası (kısa olduğu için "
                     f"tek başına eşik dışında kaldı).")
    if r.get("n_checked") is not None:
        lines.append(f"Geometrik olarak uygun {r.get('n_checked', 0)} cisim kontrol edildi.")

    def fmt(i, c):
        rcs_e = f"σ_tahmin ≈ {c['rcs_est']:.2g} m²" if c["rcs_est"] is not None else \
            f"σ-indeks {c['sigma_index_db']:.1f} dB (ISS kalibrasyonu yok)"
        return [f" {i}) {c['name']} [{c['norad']}] {c['type'] or ''}   RMS {c['rms']:.1f} Hz   Δt {c['dt']:+.2f} s   "
                f"ofset {c['offset']:+.1f} Hz   taşıyıcı {c['carrier']:+.0f} Hz   uyum %{100 * c['inlier']:.0f}",
                f"    Yükseklik {c['alt_km']:.0f} km   hız {c['speed_kms']:.2f} km/s   "
                f"Senden az {c['az_rx']:.1f}° el {c['el_rx']:.1f}°  menzil {c['rng_rx']:.0f} km",
                f"    GRAVES'ten az {c['az_tx']:.1f}° el {c['el_tx']:.1f}°  "
                f"(sektör {c['sector'] or 'dışı'}{'' if c['in_zone'] else ', tarama bölgesi dışı'})  Rt {c['rng_tx']:.0f} km",
                f"    RCS katalog {c['rcs_cat']:.2g} m² ({c['rcs_src']})   {rcs_e}   "
                f"anten {c['gain_db']:+.1f} dB (eksenden {c['off_axis']:.0f}°)"]

    if r.get("cands"):
        lines.append("Adaylar:")
        for i, c in enumerate(r["cands"], 1):
            lines += fmt(i, c)
    if r.get("status") == "KISA":
        lines.append(f"KISA PING: iz {LONG_SPAN_S:.0f} s'den kısa; kısa bir izin eğimine gökyüzündeki birçok "
                     f"cisim uyabildiği için kesin atama yapılmıyor"
                     + (f" ({r.get('n_accept', 0)} cisim eşik içinde)." if r.get("n_accept") else "."))
    elif r.get("status") == "OLASI":
        lines.append("OLASI: kısa ping, eşik içinde tek ve çok iyi uyan aday var (kesin değil).")
    if r.get("status") == "UNKNOWN":
        lines.append("Katalogdaki hiçbir cisim bu Doppler eğrisine uymadı → UNKNOWN.")
        lines.append("Olası nedenler: kataloğa girmemiş/eski TLE'li cisim (Space-Track tam kataloğunu deneyin), "
                     "manevra, yanlış frekans/ofset ayarı.")
        if r.get("near"):
            lines.append("En yakın (ama eşik dışı) cisimler:")
            for i, c in enumerate(r["near"], 1):
                lines += fmt(i, c)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Arayüz (Tkinter + Matplotlib)
# --------------------------------------------------------------------------
STATUS_COLORS = {"EŞLEŞTİ": "#3ddc84", "BELİRSİZ": "#ffb300", "UNKNOWN": "#ff4d4d",
                 "İZLENİYOR": "#ffffff", "AY": "#ffff66", "METEOR": "#66e0ff", "PARALEL": "#d58cff",
                 "PARÇA": "#9fd3a0", "OLASI": "#c6e377", "KISA": "#9e9e9e"}
LABELLED = {"EŞLEŞTİ", "BELİRSİZ", "UNKNOWN", "OLASI", "PARALEL", "PARÇA", "AY"}

FIELDS = [
    ("dial_mhz", "Telsiz frekansı (MHz)", float),
    ("ref_err_10mhz_hz", "10 MHz'de ölçülen hata (Hz)", float),
    ("locator", "Locator", str),
    ("rx_alt_m", "İstasyon yüksekliği (m)", float),
    ("ant_az", "Anten azimut (°)", float),
    ("ant_el", "Anten elevasyon (°)", float),
    ("ant_bw", "Anten hüzme genişliği (°)", float),
    ("ant_fb_db", "Anten ön/arka (dB)", float),
    ("snr_thr_db", "Tespit SNR eşiği (dB)", float),
    ("rms_thr_hz", "Eşleşme RMS eşiği (Hz)", float),
    ("max_offset_hz", "Maks. frekans ofseti (±Hz)", float),
    ("max_dt_s", "Maks. TLE zaman kayması (±s)", float),
    ("carriers", "GRAVES taşıyıcı ofsetleri (Hz)", str),
    ("audio_lo", "Ses alt sınır (Hz)", float),
    ("audio_hi", "Ses üst sınır (Hz)", float),
    ("waterfall_s", "Şelale süresi (s)", float),
    ("pred_n", "Tahmin eğrisi sayısı", int),
    ("rotator_port", "Rotor COM (GS-232, boş=yok)", str),
    ("rotator_baud", "Rotor baud", int),
]
LIVE_KEYS = {"ant_az", "ant_el", "ant_bw", "ant_fb_db", "snr_thr_db", "rms_thr_hz", "max_offset_hz",
             "max_dt_s", "carriers", "pred_n", "locator", "rx_alt_m", "zone_only", "show_pings",
             "learned_offset", "calib_K", "replay_speed"}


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
            self.log(f"Locator hatası: {e}")
            self.cfg["locator"] = DEFAULTS["locator"]
            self.engine.set_cfg(self.cfg)

        self.root = tk.Tk()
        self.root.title(APP_TITLE)
        self.root.geometry("1600x950")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        main = ttk.Panedwindow(self.root, orient="horizontal")
        main.pack(fill="both", expand=True)
        left = ttk.Frame(main, padding=6)
        right = ttk.Panedwindow(main, orient="vertical")
        main.add(left, weight=0)
        main.add(right, weight=1)

        # --- ayar paneli ---
        r = 0
        ttk.Label(left, text="Ses kartı").grid(row=r, column=0, sticky="w")
        self.dev_var = tk.StringVar()
        self.dev_cb = ttk.Combobox(left, textvariable=self.dev_var, width=42, state="readonly")
        self.dev_cb.grid(row=r, column=1, sticky="we")
        ttk.Button(left, text="↻", width=3, command=self.refresh_devices).grid(row=r, column=2)
        r += 1
        ttk.Label(left, text="Örnekleme (Hz)").grid(row=r, column=0, sticky="w")
        self.fs_var = tk.StringVar(value=str(self.cfg["samplerate"]))
        ttk.Combobox(left, textvariable=self.fs_var, values=["48000", "44100", "96000"], width=10,
                     state="readonly").grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Label(left, text="Mod").grid(row=r, column=0, sticky="w")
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
        ttk.Checkbutton(left, text="Beklenen Doppler eğrilerini çiz", variable=self.pred_var).grid(
            row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.zone_var = tk.BooleanVar(value=bool(self.cfg.get("zone_only", True)))
        ttk.Checkbutton(left, text="Yalnızca GRAVES'in aydınlattığı bölgedeki cisimler",
                        variable=self.zone_var).grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.pings_var = tk.BooleanVar(value=bool(self.cfg.get("show_pings", False)))
        ttk.Checkbutton(left, text="Kısa pingleri (KISA) tabloda/etiketle göster",
                        variable=self.pings_var).grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        self.rec_var = tk.BooleanVar(value=bool(self.cfg.get("record_wav", False)))
        ttk.Checkbutton(left, text="Sesi WAV olarak kaydet (sonra tekrar oynatmak için)",
                        variable=self.rec_var).grid(row=r, column=0, columnspan=2, sticky="w")
        r += 1
        ttk.Label(left, text="WAV oynatma hızı").grid(row=r, column=0, sticky="w")
        self.speed_var = tk.StringVar(value=str(self.cfg.get("replay_speed", "4")))
        ttk.Combobox(left, textvariable=self.speed_var, values=["1", "2", "4", "8", "max"], width=10,
                     state="readonly").grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Separator(left).grid(row=r, column=0, columnspan=3, sticky="we", pady=4)
        r += 1
        ttk.Label(left, text="Space-Track kullanıcı").grid(row=r, column=0, sticky="w")
        self.st_user = tk.StringVar(value=self.cfg.get("spacetrack_user", ""))
        ttk.Entry(left, textvariable=self.st_user, width=22).grid(row=r, column=1, sticky="w")
        r += 1
        ttk.Label(left, text="Space-Track şifre").grid(row=r, column=0, sticky="w")
        self.st_pass = tk.StringVar(value="")
        ttk.Entry(left, textvariable=self.st_pass, width=22, show="*").grid(row=r, column=1, sticky="w")
        r += 1
        bf = ttk.Frame(left)
        bf.grid(row=r, column=0, columnspan=3, pady=6, sticky="we")
        self.btn_start = ttk.Button(bf, text="▶ Başlat", command=self.on_start)
        self.btn_start.pack(side="left", padx=2)
        self.btn_stop = ttk.Button(bf, text="■ Durdur", command=self.on_stop, state="disabled")
        self.btn_stop.pack(side="left", padx=2)
        ttk.Button(bf, text="Uygula", command=self.on_apply).pack(side="left", padx=2)
        ttk.Button(bf, text="TLE güncelle", command=lambda: self.update_catalog(True)).pack(side="left", padx=2)
        r += 1
        bf2 = ttk.Frame(left)
        bf2.grid(row=r, column=0, columnspan=3, pady=2, sticky="we")
        self.btn_replay = ttk.Button(bf2, text="WAV oynat…", command=self.on_replay)
        self.btn_replay.pack(side="left", padx=2)
        ttk.Button(bf2, text="Öğrenilen ofseti sıfırla", command=self.reset_offset).pack(side="left", padx=2)
        r += 1
        self.info_var = tk.StringVar(value="")
        ttk.Label(left, textvariable=self.info_var, justify="left", wraplength=360).grid(
            row=r, column=0, columnspan=3, sticky="w")
        r += 1
        ttk.Button(left, text="Log klasörünü aç", command=self.open_logs).grid(row=r, column=0, sticky="w")

        # --- şelale ---
        top = ttk.Frame(right)
        right.add(top, weight=3)
        self.fig = Figure(figsize=(10, 5.5), dpi=100, facecolor="#111")
        self.ax = self.fig.add_subplot(111)
        self.ax.set_facecolor("#000")
        self.fig.subplots_adjust(left=0.06, right=0.99, top=0.95, bottom=0.09)
        self.canvas = FigureCanvasTkAgg(self.fig, master=top)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.im = None
        self.overlay = []

        # --- tablo + detay + log ---
        bottom = ttk.Panedwindow(right, orient="horizontal")
        right.add(bottom, weight=2)
        tf = ttk.Frame(bottom)
        bottom.add(tf, weight=3)
        cols = ("id", "utc", "durum", "aday", "norad", "rms", "alt", "hiz", "azel", "graves", "snr", "rcs", "alt2")
        heads = ("#", "Başlangıç UTC", "Durum", "En olası cisim", "NORAD", "RMS Hz", "Yük. km",
                 "Hız km/s", "Az/El (senden)", "GRAVES az/el/sek", "SNR dB", "σ m²", "Diğer adaylar")
        widths = (40, 80, 85, 190, 60, 60, 60, 60, 100, 120, 55, 70, 260)
        self.tree = ttk.Treeview(tf, columns=cols, show="headings", height=12)
        for c, h, w in zip(cols, heads, widths):
            self.tree.heading(c, text=h)
            self.tree.column(c, width=w, anchor="w", stretch=(c in ("aday", "alt2")))
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for st, col in STATUS_COLORS.items():
            self.tree.tag_configure(st, background=col if st not in ("İZLENİYOR",) else "#f0f0f0")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_detail())
        df = ttk.Notebook(bottom)
        bottom.add(df, weight=2)
        self.detail = tk.Text(df, wrap="word", font=("Consolas", 9), width=95)
        self.logtxt = tk.Text(df, wrap="word", font=("Consolas", 9))
        df.add(self.detail, text="Detay")
        df.add(self.logtxt, text="Log")
        self.selected_id = None

        self.refresh_devices()
        self.rot_stop = threading.Event()
        self.rot_thread = None
        self.update_catalog(False)
        self.root.after(500, self.refresh_plot)
        self.root.after(1000, self.refresh_table)
        self.root.after(200, self.pump)

    # --- yardımcılar ---
    def log(self, msg):
        self.logq.put(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")

    def pump(self):
        try:
            while True:
                m = self.logq.get_nowait()
                self.logtxt.insert("end", m + "\n")
                self.logtxt.see("end")
        except queue.Empty:
            pass
        try:
            while True:
                ev, val = self.engine.events.get_nowait()
                if ev == "calib":
                    self.cfg["calib_K"] = val
                    save_config(self.cfg)
                elif ev == "offset":
                    self.cfg["learned_offset"] = val
                    save_config(self.cfg)
                elif ev == "replay_done":
                    self.log("Oynatma bitti — sonuçlar tabloda. Yeni işlem için Durdur'a basın.")
        except queue.Empty:
            pass
        self.update_info()
        self.root.after(300, self.pump)

    def update_info(self):
        e = self.engine
        cat = e.catalog
        k = self.cfg.get("calib_K")
        s = [f"Katalog: {len(cat)} cisim" +
             (f" (yüklendi {datetime.fromtimestamp(cat.loaded_at).strftime('%d.%m %H:%M')})" if cat.loaded_at else "")]
        if e.geo:
            s.append(f"İstasyon: {e.geo.rx_lat:.4f}, {e.geo.rx_lon:.4f}")
        try:
            off = float(self.vars["ref_err_10mhz_hz"].get()) * 14.305
            s.append(f"143 MHz düzeltmesi: {off:+.1f} Hz")
        except ValueError:
            pass
        lo = self.cfg.get("learned_offset")
        s.append(f"Öğrenilen ofset: {'%+.1f Hz' % lo if lo is not None else 'henüz yok (uzun net eşleşme bekleniyor)'}")
        s.append(f"σ kalibrasyonu (ISS): {'K=%.1f dB' % k if k is not None else 'yok'}")
        if e.running:
            if e.spec is not None and not e.spec.ready:
                s.append("Gürültü tabanı öğreniliyor…")
            s.append(f"{'WAV OYNATMA  ' if e.replaying else ''}Meteor: {e.tracker.meteors}   "
                     f"Aktif iz: {len(e.tracker.active)}   Statik/darbe karesi: {e.impulses}   Taşma: {e.overflows}")
        mi = e.moon_info
        if mi:
            s.append(f"Ay: {'görünür' if mi['visible'] else 'görünmez'} (GRAVES el {mi['el_tx']:.0f}°, "
                     f"sen el {mi['el_rx']:.0f}°), Doppler {mi['fd']:+.0f} Hz")
        self.info_var.set("\n".join(s))

    def refresh_devices(self):
        try:
            import sounddevice as sd
            devs = sd.query_devices()
            apis = sd.query_hostapis()
            self.dev_list = [(i, f"{i}: {d['name']} [{apis[d['hostapi']]['name']}]")
                             for i, d in enumerate(devs) if d["max_input_channels"] > 0]
        except Exception as e:
            self.dev_list = []
            self.log(f"Ses kartları listelenemedi: {e}")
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
                raise ValueError(f"'{label}' geçersiz: {raw}")
        locator_to_latlon(cfg["locator"])
        cfg["samplerate"] = int(self.fs_var.get())
        cfg["mode"] = self.mode_var.get()
        cfg["show_pred"] = bool(self.pred_var.get())
        cfg["zone_only"] = bool(self.zone_var.get())
        cfg["show_pings"] = bool(self.pings_var.get())
        cfg["record_wav"] = bool(self.rec_var.get())
        cfg["replay_speed"] = self.speed_var.get()
        cfg["device"] = self.dev_var.get()
        cfg["spacetrack_user"] = self.st_user.get().strip()
        if cfg["audio_hi"] <= cfg["audio_lo"] + 200:
            raise ValueError("Ses aralığı çok dar")
        return cfg

    def on_apply(self):
        from tkinter import messagebox
        try:
            new = self.read_form()
        except ValueError as e:
            messagebox.showerror("Ayar hatası", str(e))
            return
        if self.engine.running:
            changed = [k for k in new if new.get(k) != self.cfg.get(k) and k not in LIVE_KEYS
                       and k not in ("device", "show_pred", "rotator_port", "rotator_baud", "spacetrack_user")]
            if changed:
                self.log("Not: frekans/mod/ses ayarları Durdur→Başlat sonrası geçerli olur: " + ", ".join(changed))
                for k in changed:
                    new[k] = self.cfg[k]
        self.cfg = new
        self.engine.set_cfg(self.cfg)
        save_config(self.cfg)
        self.restart_rotator()
        self.log("Ayarlar uygulandı")

    def on_start(self):
        from tkinter import messagebox
        try:
            self.cfg = self.read_form()
        except ValueError as e:
            messagebox.showerror("Ayar hatası", str(e))
            return
        sel = self.dev_var.get()
        idx = next((i for i, lbl in self.dev_list if lbl == sel), None)
        if idx is None:
            messagebox.showerror("Ses kartı", "Önce ses kartını seçin")
            return
        if len(self.engine.catalog) == 0:
            if not messagebox.askyesno("Katalog boş", "TLE kataloğu henüz yüklenmedi. Yine de başlatılsın mı?"):
                return
        save_config(self.cfg)
        try:
            self.engine.start(self.cfg, idx)
        except Exception as e:
            messagebox.showerror("Başlatılamadı", f"{e}\n\nİpucu: MME veya WASAPI altında alıcının bağlı olduğu ses girişini "
                                                  f"ve 48000 Hz'i deneyin.")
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
            messagebox.showerror("Ayar hatası", str(e))
            return
        path = filedialog.askopenfilename(title="Kayıt seç", initialdir=str(LOG_DIR),
                                          filetypes=[("WAV", "*.wav"), ("Tümü", "*.*")])
        if not path:
            return
        save_config(self.cfg)
        try:
            self.engine.start_replay(self.cfg, path, self.cfg.get("replay_speed", "4"))
        except Exception as e:
            messagebox.showerror("Oynatılamadı", str(e))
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
        self.log("Öğrenilen ofset sıfırlandı")

    def on_stop(self):
        threading.Thread(target=self.engine.stop, daemon=True).start()
        self.btn_start.configure(state="normal")
        self.btn_replay.configure(state="normal")
        self.btn_stop.configure(state="disabled")

    def on_close(self):
        try:
            self.cfg.update({k: v for k, v in self.read_form().items()})
        except Exception:
            pass
        save_config(self.cfg)
        self.rot_stop.set()
        if self.engine.running:
            self.engine.stop()
        self.root.destroy()

    def open_logs(self):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(LOG_DIR))
        else:
            self.log(f"Log klasörü: {LOG_DIR}")

    def update_catalog(self, force):
        user, pw = self.st_user.get().strip(), self.st_pass.get()

        def work():
            cat = self.engine.catalog
            try:
                if force or len(cat) == 0:
                    self.log("TLE kontrol ediliyor / indiriliyor…")
                cat.update(force=force, st_user=user, st_pass=pw,
                           max_age_h=float(self.cfg.get("tle_max_age_h", 12)), log=self.log)
                cat.load(log=self.log)
                self.engine.matcher.reset()
            except Exception as e:
                self.log(f"Katalog hatası: {e}")
        threading.Thread(target=work, daemon=True).start()

    # --- rotor okuma (K3NG / GS-232) ---
    def restart_rotator(self):
        self.rot_stop.set()
        if self.rot_thread is not None:
            self.rot_thread.join(timeout=2)
        port = str(self.cfg.get("rotator_port", "")).strip()
        if not port:
            return
        self.rot_stop = threading.Event()
        self.rot_thread = threading.Thread(target=self._rot_loop, args=(port, int(self.cfg.get("rotator_baud", 9600)),
                                                                       self.rot_stop), daemon=True)
        self.rot_thread.start()

    def _rot_loop(self, port, baud, stop):
        try:
            import serial
        except ImportError:
            self.log("Rotor okuma için 'pip install pyserial' gerekli")
            return
        try:
            ser = serial.Serial(port, baud, timeout=1)
        except Exception as e:
            self.log(f"Rotor portu açılamadı ({port}): {e}")
            return
        self.log(f"Rotor okunuyor: {port}")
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
                        self.cfg["ant_az"] = az
                        self.engine.set_cfg(self.cfg)
                        self.root.after(0, lambda a=az: self.vars["ant_az"].set(f"{a:.0f}"))
            except Exception as e:
                self.log(f"Rotor okuma hatası: {e}")
                stop.wait(5)
            stop.wait(2.0)
        try:
            ser.close()
        except Exception:
            pass

    # --- çizim ---
    def refresh_plot(self):
        try:
            self._draw()
        except Exception:
            self.log("Çizim hatası:\n" + traceback.format_exc())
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
                   if tr.t_last > tnow - W and (tr.pts or tr.kind == "METEOR")]
            preds = list(e.preds) if self.cfg.get("show_pred") else []
            mi = e.moon_info
        if self.im is None:
            self.ax.clear()
            self.im = self.ax.imshow(img, aspect="auto", origin="lower", cmap="viridis",
                                     extent=[axis[0], axis[-1], -W, 0], vmin=0, vmax=25,
                                     interpolation="nearest")
            self.ax.set_xlabel("Doppler (Hz, 143.050 MHz'e göre)", color="w")
            self.ax.set_ylabel("Zaman (s, şimdi = 0)", color="w")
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
            self.overlay.append(ax.axvline(mi["fd"], color=STATUS_COLORS["AY"], lw=0.8, ls=":", alpha=0.8))
            self.overlay.append(ax.text(mi["fd"], -W * 0.98, " AY", color=STATUS_COLORS["AY"], fontsize=8))
        show_pings = bool(self.cfg.get("show_pings"))
        for kind, status, pts, tid, best, par in trs:
            col = STATUS_COLORS.get(status, "#ffffff")
            if kind == "METEOR":
                self.overlay.append(ax.scatter(pts[:, 1], pts[:, 0] - tnow, s=8, c=col, marker="x", alpha=0.6))
                continue
            if status not in LABELLED and par is None:
                # izleniyor / kısa ping: sade gri nokta, etiket yok (istenirse göster)
                self.overlay += ax.plot(pts[:, 1], pts[:, 0] - tnow, ".", ms=2, color="#bbbbbb", alpha=0.7)
                if not show_pings or status != "KISA":
                    continue
                lbl = f"#{tid} ping" + (f" ({best['name'][:16]}?)" if best is not None else "")
                self.overlay.append(ax.text(pts[-1, 1], pts[-1, 0] - tnow, " " + lbl, color="#bbbbbb",
                                            fontsize=7, va="top"))
                continue
            self.overlay += ax.plot(pts[:, 1], pts[:, 0] - tnow, ".", ms=3, color=col)
            if best is not None:
                lbl = f"#{tid} {best['name'][:20]}" + ("?" if status == "OLASI" else "")
            elif par is not None:
                lbl = f"#{tid} ∥#{par[0]} {par[1]:+.0f}Hz"
            else:
                lbl = f"#{tid} {status}"
            self.overlay.append(ax.text(pts[-1, 1], pts[-1, 0] - tnow, " " + lbl, color=col,
                                        fontsize=8, fontweight="bold", va="top"))
        ax.set_title(f"GRAVES yankıları — {utc_str(tnow)} UTC", color="w", fontsize=10)
        self.canvas.draw_idle()

    def refresh_table(self):
        try:
            self._table()
        except Exception:
            self.log("Tablo hatası:\n" + traceback.format_exc())
        self.root.after(1000, self.refresh_table)

    def _table(self):
        e = self.engine
        with e.lock:
            show_pings = bool(self.cfg.get("show_pings"))
            trs = [tr for tr in e.tracker.all() if tr.kind != "METEOR" and (tr.confirmed or tr.kind == "MOON")
                   and (show_pings or tr.status not in ("KISA", "İZLENİYOR"))]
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
                    status = "PARALEL"
                    b = other.best()
            alts = ""
            if tr.result:
                if tr.result.get("cands"):
                    alts = ", ".join(f"{c['name'][:16]}({c['rms']:.0f})" for c in tr.result["cands"][1:4])
                elif tr.result.get("near"):
                    alts = "yakın: " + ", ".join(f"{c['name'][:16]}({c['rms']:.0f})" for c in tr.result["near"][:3])
            if b:
                sig = f"{b['rcs_est']:.2g}" if b["rcs_est"] is not None else f"[{b['rcs_cat']:.2g}]"
                nm = b["name"] + ("?" if status in ("OLASI", "KISA") else "")
                vals = (tr.id, utc_str(tr.t0), status, nm, b["norad"], f"{b['rms']:.1f}",
                        f"{b['alt_km']:.0f}", f"{b['speed_kms']:.2f}", f"{b['az_rx']:.0f}/{b['el_rx']:.0f}",
                        f"{b['az_tx']:.0f}/{b['el_tx']:.0f}/{b['sector'] or '-'}", f"{tr.peak:.0f}", sig, alts)
            else:
                vals = (tr.id, utc_str(tr.t0), status, "UNKNOWN" if status == "UNKNOWN" else "",
                        "", "", "", "", "", "", f"{tr.peak:.0f}", "", alts)
            tag = status if status in STATUS_COLORS else "İZLENİYOR"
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
            self.detail.delete("1.0", "end")
            self.detail.insert("1.0", txt)

    def run(self):
        self.root.mainloop()


# --------------------------------------------------------------------------
# Sentetik uçtan uca test (ses kartı ve internet gerekmez)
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
    cat._set(names, ["PAY"] * n, ["tahmin"] * n, sats, norads, [1.0] * n)
    return cat, t_ref


def _synth_audio(rng, fs, dur, t0, tg, fdj, dial, radio_err_hz=7.0):
    """Gerçekçi test sesi: IC-705 benzeri filtre, filtre dışı sessizlik, statik tıkırtıları,
    kısa gürültü patlamaları, sabit kuş, GRAVES taramasıyla kesik kesik ana yankı ve paralel yankı."""
    n = int(dur * fs)
    tt = np.arange(n) / fs
    f_aud = np.interp(t0 + tt, tg, fdj) + F0_HZ + radio_err_hz - dial
    phase = 2 * np.pi * np.cumsum(f_aud) / fs
    gate = ((tt % 6.5) < 2.5).astype(float)
    gate2 = (((tt % 6.5) > 3.0) & ((tt % 6.5) < 5.0)).astype(float)
    sig = 0.006 * gate * np.sin(phase) + 0.004 * gate2 * np.sin(phase - 2 * np.pi * 45.0 * tt)
    # filtrelenmiş gürültü: 350..2900 Hz geçirgen, dışı -25 dB
    w = rng.normal(0, 1.0, n)
    W = np.fft.rfft(w)
    f = np.fft.rfftfreq(n, 1 / fs)
    resp = np.where((f > 350) & (f < 2900), 1.0, 0.056)
    resp *= 1.0 + 0.3 * np.sin(f / 300.0)          # dalgalı geçirgen bant
    noise = np.fft.irfft(W * resp, n) * 0.05
    x = sig + noise + 0.004 * np.sin(2 * np.pi * 2700 * tt)
    # statik tıkırtıları (geniş bantlı darbeler)
    for tc in rng.uniform(0, dur, int(dur * 2)):
        i = int(tc * fs)
        L = int(fs * rng.uniform(0.002, 0.02))
        x[i:i + L] += rng.normal(0, 0.6, len(x[i:i + L]))
    # kısa dar bant gürültü patlamaları / meteor benzeri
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
        if tr.status == "EŞLEŞTİ" and hit:
            ok_found = True
        if tr.status in ("EŞLEŞTİ", "BELİRSİZ", "OLASI", "UNKNOWN") and not hit:
            false_lab.append(tr)
    print(f"\n===== {label} =====")
    for tr in trs:
        if tr.status in LABELLED or tr.par:
            print(describe_track(tr, by_id).split("\n")[0])
            b = tr.best()
            if b:
                print(f"   -> {b['name']} [{b['norad']}] RMS {b['rms']:.1f} Hz ofset {b['offset']:+.1f}")
    n_short = sum(1 for tr in trs if tr.status == "KISA")
    par_ok = any(tr.par and abs(abs(tr.par[1]) - 45.0) < 4.0 for tr in trs)
    print(f"Onaylı iz: {len(trs)}  KISA(etiketsiz): {n_short}  meteor: {eng.tracker.meteors}  "
          f"statik kare: {eng.impulses}  sahte etiketli iz: {len(false_lab)}")
    for tr in false_lab:
        print("   SAHTE:", describe_track(tr, by_id).split("\n")[0])
    return ok_found, par_ok, len(false_lab)


def selftest(locator="KM69", seed=7):
    rng = np.random.default_rng(seed)
    print("Sentetik katalog oluşturuluyor…")
    cat, t_ref = _synth_catalog(rng)
    lat, lon = locator_to_latlon(locator)
    geo = Geometry(lat, lon, 0.9)
    cfg = dict(DEFAULTS)
    dial = F0_HZ - 1500.0
    cfg.update(locator=locator, ant_az=290.0, dial_mhz=dial / 1e6, ref_err_10mhz_hz=0.0)
    dur = 140.0
    tgt = _find_target(cat, geo, t_ref, dur)
    if tgt is None:
        print("6 saat içinde uygun geçiş bulunamadı, farklı seed deneyin")
        return 1
    j, t0, tg, fdj = tgt
    print(f"Hedef: {cat.names[j]} @ {utc_str(t0)} UTC, Doppler {fdj[0]:+.0f} → {fdj[-1]:+.0f} Hz")
    fs = 48000
    x = _synth_audio(rng, fs, dur, t0, tg, fdj, dial)

    # --- 1) doğrudan işleme ---
    eng = Engine(log=lambda m: None)
    eng.catalog = cat
    eng.matcher = Matcher(cat, None)
    eng._setup(cfg, fs)
    blk = int(fs * 0.1)
    ts = time.time()
    for i in range(0, len(x), blk):
        eng.process_block(x[i:i + blk], t0 + i / fs)
    eng.tracker.update(t0 + dur + TRACK_GAP_S + 1, [], cfg["snr_thr_db"])
    print(f"DSP süresi: {time.time() - ts:.1f} s")
    eng._run_matches(force_all=True)
    ok1, par1, false1 = _evaluate(eng, int(cat.norad[j]), "Doğrudan işleme")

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
        cfg2["dial_mhz"] = 143.0   # yanlış değer: .json'daki doğru değer kullanılmalı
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
        ok2, par2, false2 = _evaluate(eng2, int(cat.norad[j]), "WAV kaydet → oynat")
    finally:
        LOG_DIR = old

    good = ok1 and ok2 and false1 == 0 and false2 == 0
    print("\nSONUÇ:", "BAŞARILI" if good else "BAŞARISIZ",
          f"| hedef: {ok1}/{ok2}  paralel iz: {par1}/{par2}  sahte etiket: {false1}/{false2}")
    return 0 if good else 2


def main():
    ap = argparse.ArgumentParser(description=APP_TITLE)
    ap.add_argument("--selftest", action="store_true", help="Sentetik uçtan uca test")
    ap.add_argument("--locator", default="KM69")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    if a.selftest:
        sys.exit(selftest(a.locator, a.seed))
    App().run()


if __name__ == "__main__":
    main()
