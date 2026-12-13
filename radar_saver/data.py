"""Live data from Environment and Climate Change Canada (MSC GeoMet / MSC API).

* Radar: the North American 1 km composite, fetched as a WMS image in the
  discrete 14-colour style and decoded back into intensity levels 0-14.
* Surface observation and warnings: the "citypage" feed for the nearest site.
"""
import datetime as dt
import io
import json
import math
import os
import re
import time
from dataclasses import dataclass, field

import numpy as np
import requests
from PIL import Image, ImageFilter

from . import __version__
from .config import CACHE_DIR
from .geo import AzEq

WMS_URL = "https://geo.weather.gc.ca/geomet"
CITY_URL = "https://api.weather.gc.ca/collections/citypageweather-realtime/items"
USER_AGENT = f"radar-saver/{__version__}"
TIMEOUT = 25

LAYERS = {
    "rain": ("RADAR_1KM_RRAI", "Radar-Rain_Dis-14colors"),
    "snow": ("RADAR_1KM_RSNO", "Radar-Snow_Dis-14colors"),
}

# The 14 colours of the discrete radar styles, weakest to strongest.
PALETTE = np.array([
    (153, 204, 255), (0, 153, 255), (0, 255, 102), (0, 204, 0), (0, 153, 0),
    (0, 102, 0), (255, 255, 0), (255, 204, 0), (255, 153, 0), (255, 102, 0),
    (255, 0, 0), (255, 2, 153), (153, 51, 203), (102, 0, 152),
], dtype=np.int16)

# Lower bound of each level, from the official legends.
RATES = {
    "rain": ([0.1, 1, 2, 4, 8, 12, 16, 24, 32, 50, 64, 100, 125, 200], "MM/H"),
    "snow": ([0.1, 0.2, 0.3, 0.5, 0.75, 1, 1.5, 2, 3, 4, 5, 7.5, 10, 20], "CM/H"),
}


@dataclass
class RadarFrame:
    levels: np.ndarray            # H x W uint8, 0 = no echo, 1..14 = intensity
    bbox: tuple                   # lat_min, lon_min, lat_max, lon_max
    kind: str                     # "rain" | "snow"
    time: dt.datetime | None      # valid time of the composite (UTC)
    fetched: float                # time.time() when downloaded
    stats: dict = field(default_factory=dict)


def _session():
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def rate_label(kind, level):
    """'>= 4 MM/H' style label for an intensity level."""
    rates, unit = RATES[kind]
    level = int(max(1, min(14, level)))
    v = rates[level - 1]
    return f"{v:g} {unit}"


# ----------------------------------------------------------------- radar

def decode_levels(png_bytes):
    """Turn a styled radar PNG into an array of intensity levels 0..14."""
    rgba = np.asarray(Image.open(io.BytesIO(png_bytes)).convert("RGBA"), dtype=np.int16)
    rgb, alpha = rgba[..., :3], rgba[..., 3]
    levels = np.zeros(alpha.shape, dtype=np.uint8)
    todo = alpha > 40
    for i, colour in enumerate(PALETTE, start=1):
        hit = todo & (np.abs(rgb - colour).max(axis=-1) <= 6)
        levels[hit] = i
        todo &= ~hit
    if todo.any():  # anti-aliased or unexpected colours: snap to the nearest
        px = rgb[todo].astype(np.int32)
        d = ((px[:, None, :] - PALETTE[None, :, :].astype(np.int32)) ** 2).sum(axis=-1)
        levels[todo] = d.argmin(axis=1).astype(np.uint8) + 1
    return levels


def latest_time(session, layer):
    """Most recent valid time the server advertises for a layer."""
    r = session.get(WMS_URL, timeout=TIMEOUT, params={
        "service": "WMS", "version": "1.3.0", "request": "GetCapabilities", "layer": layer})
    r.raise_for_status()
    m = re.search(r'<Dimension name="time"[^>]*default="([^"]+)"', r.text)
    return m.group(1) if m else None


def frame_stats(levels, bbox, proj, range_km, kind):
    """Scope statistics: coverage, nearest and strongest echo."""
    h, w = levels.shape
    lat_min, lon_min, lat_max, lon_max = bbox
    lats = lat_max - (np.arange(h) + 0.5) / h * (lat_max - lat_min)
    lons = lon_min + (np.arange(w) + 0.5) / w * (lon_max - lon_min)
    lon_g, lat_g = np.meshgrid(lons, lats)
    x, y = proj.forward(lat_g, lon_g)
    dist = np.hypot(x, y)
    scope = dist <= range_km
    echo = scope & (levels > 0)
    stats = {"coverage": float(echo.sum()) / max(1, int(scope.sum())),
             "nearest": None, "strongest": None, "overhead": False}
    if not echo.any():
        return stats

    def locate(mask):
        d = np.where(mask, dist, np.inf)
        i = np.unravel_index(int(d.argmin()), d.shape)
        return (math.degrees(math.atan2(x[i], y[i])) % 360.0, float(dist[i]))

    stats["nearest"] = locate(echo)
    px_km = (lat_max - lat_min) * 111.2 / h
    stats["overhead"] = stats["nearest"][1] <= max(2.5, 2.5 * px_km)

    # Strongest: ignore single-pixel speckle by requiring a 3x3 block at that level.
    pad = np.pad(np.where(scope, levels, 0), 1)
    solid = pad[1:-1, 1:-1].copy()
    for dy in (0, 1, 2):
        for dx in (0, 1, 2):
            np.minimum(solid, pad[dy:dy + h, dx:dx + w], out=solid)
    top = int(solid.max())
    if top == 0:
        top = int(np.where(scope, levels, 0).max())
        solid = np.where(scope, levels, 0)
    brg, rng = locate(solid == top)
    stats["strongest"] = (top, rate_label(kind, top), brg, rng)
    return stats


def fetch_radar(lat, lon, range_km, kind, session=None, cache=True):
    """Download and decode the newest composite around a point.

    `cache=False` leaves the saver's on-disk copy of the last scan alone."""
    session = session or _session()
    layer, style = LAYERS[kind]
    proj = AzEq(lat, lon)
    bbox = proj.bbox(range_km)
    lat_min, lon_min, lat_max, lon_max = bbox
    km_h = (lat_max - lat_min) * 111.2
    km_w = (lon_max - lon_min) * 111.2 * math.cos(math.radians(lat))
    res = max(0.6, max(km_h, km_w) / 1800.0)  # km per pixel; data is 1 km
    width = int(max(64, min(2000, round(km_w / res))))
    height = int(max(64, min(2000, round(km_h / res))))

    when = None
    try:
        when = latest_time(session, layer)
    except (requests.RequestException, ValueError):
        pass
    params = {
        "service": "WMS", "version": "1.3.0", "request": "GetMap",
        "layers": layer, "styles": style, "crs": "EPSG:4326",
        # WMS 1.3.0 + EPSG:4326 = latitude first
        "bbox": f"{lat_min:.5f},{lon_min:.5f},{lat_max:.5f},{lon_max:.5f}",
        "width": width, "height": height, "format": "image/png", "transparent": "true",
    }
    if when:
        params["time"] = when
    r = session.get(WMS_URL, params=params, timeout=TIMEOUT)
    r.raise_for_status()
    if "image" not in r.headers.get("Content-Type", ""):
        raise ValueError("radar server returned no image: " + r.text[:200].strip())
    png = r.content
    levels = decode_levels(png)
    valid = None
    if when:
        try:
            valid = dt.datetime.fromisoformat(when.replace("Z", "+00:00"))
        except ValueError:
            valid = None
    frame = RadarFrame(levels, bbox, kind, valid, time.time())
    frame.stats = frame_stats(levels, bbox, proj, range_km, kind)
    if cache:
        _save_radar_cache(png, frame, lat, lon, range_km)
    return frame


def _cache_key(lat, lon, range_km):
    return [round(lat, 4), round(lon, 4), int(range_km)]


def _save_radar_cache(png, frame, lat, lon, range_km):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(os.path.join(CACHE_DIR, "radar.png"), "wb") as fh:
            fh.write(png)
        meta = {"key": _cache_key(lat, lon, range_km), "bbox": list(frame.bbox),
                "kind": frame.kind, "fetched": frame.fetched,
                "time": frame.time.isoformat() if frame.time else None}
        with open(os.path.join(CACHE_DIR, "radar.json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh)
    except OSError:
        pass


def load_cached_radar(lat, lon, range_km, max_age_s=3 * 3600):
    """Last downloaded frame for this location, so the scope starts instantly."""
    try:
        with open(os.path.join(CACHE_DIR, "radar.json"), encoding="utf-8") as fh:
            meta = json.load(fh)
        if meta.get("key") != _cache_key(lat, lon, range_km):
            return None
        if time.time() - meta["fetched"] > max_age_s:
            return None
        with open(os.path.join(CACHE_DIR, "radar.png"), "rb") as fh:
            levels = decode_levels(fh.read())
        when = dt.datetime.fromisoformat(meta["time"]) if meta.get("time") else None
        frame = RadarFrame(levels, tuple(meta["bbox"]), meta["kind"], when, meta["fetched"])
        frame.stats = frame_stats(levels, frame.bbox, AzEq(lat, lon), range_km, frame.kind)
        return frame
    except (OSError, ValueError, KeyError, TypeError):
        return None


# ------------------------------------------------------------ conditions

def _en(node):
    """Unwrap the feed's {'value': {'en': x}} / {'en': x} nesting."""
    for _ in range(3):
        if isinstance(node, dict):
            if "value" in node:
                node = node["value"]
            elif "en" in node:
                node = node["en"]
            else:
                return None
        else:
            break
    return None if isinstance(node, dict) else node


def _num(node):
    v = _en(node)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _warning_text(w):
    if isinstance(w, str):
        return w
    if isinstance(w, dict):
        for key in ("description", "name", "title", "type", "event"):
            v = _en(w.get(key)) if key in w else None
            if isinstance(v, str) and v.strip():
                return v.strip()
    return None


def _warnings(node):
    out = []
    if isinstance(node, dict):
        node = node.get("events") or node.get("event") or node.get("warnings") or [node]
    if isinstance(node, list):
        for w in node:
            t = _warning_text(w)
            if t and t.upper() not in out:
                out.append(t.upper())
    return out


def fetch_conditions(lat, lon, session=None):
    """Current surface observation from the nearest Weather Canada site."""
    session = session or _session()
    pad = 0.75
    r = session.get(CITY_URL, timeout=TIMEOUT, params={
        "f": "json", "limit": 20,
        "bbox": f"{lon - pad:.3f},{lat - pad:.3f},{lon + pad:.3f},{lat + pad:.3f}"})
    r.raise_for_status()
    best, best_d = None, None
    for feat in r.json().get("features", []):
        props = feat.get("properties") or {}
        cc = props.get("currentConditions") or {}
        if _num(cc.get("temperature")) is None:
            continue
        try:
            flon, flat = feat["geometry"]["coordinates"][:2]
        except (KeyError, TypeError, ValueError):
            continue
        d = math.hypot((flon - lon) * math.cos(math.radians(lat)), flat - lat)
        if best is None or d < best_d:
            best, best_d = props, d
    if best is None:
        return None
    cc = best["currentConditions"]
    wind = cc.get("wind") or {}
    obs = _en(cc.get("timestamp"))
    try:
        obs = dt.datetime.fromisoformat(obs.replace("Z", "+00:00")) if obs else None
    except (ValueError, AttributeError):
        obs = None
    cond = {
        "site": _en(best.get("name")) or "",
        "station": _en(cc.get("station")) or "",
        "obs_time": obs,
        "condition": _en(cc.get("condition")) or "",
        "temp": _num(cc.get("temperature")),
        "dewpoint": _num(cc.get("dewpoint")),
        "humidity": _num(cc.get("relativeHumidity")),
        "pressure": _num(cc.get("pressure")),
        "tendency": _en((cc.get("pressure") or {}).get("tendency")) or "",
        "wind_speed": _en(wind.get("speed")),
        "wind_dir": _en(wind.get("direction")) or "",
        "wind_bearing": _num(wind.get("bearing")),
        "wind_gust": _num(wind.get("gust")),
        "wind_chill": _num(cc.get("windChill")),
        "humidex": _num(cc.get("humidex")),
        "warnings": _warnings(best.get("warnings")),
        "fetched": time.time(),
    }
    return cond


def choose_kind(setting, cond, now=None):
    """Pick the rain or snow product. 'auto' follows the air temperature."""
    if setting in ("rain", "snow"):
        return setting
    if cond and cond.get("temp") is not None:
        return "snow" if cond["temp"] <= 0.5 else "rain"
    month = (now or dt.datetime.now()).month
    return "snow" if month in (12, 1, 2, 3) else "rain"


# ------------------------------------------------------------ echo image

def level_brightness(lv):
    """Phosphor brightness (0-1) of an intensity level; accepts arrays."""
    lv = np.asarray(lv, dtype=np.float32)
    return np.where(lv < 1.0, 0.42 * lv,
                    0.42 + 0.58 * np.clip((lv - 1.0) / 7.0, 0.0, 1.0) ** 0.85)


def level_heat(lv):
    """How far (0-1) a level burns from the base colour towards the hot colour."""
    return np.clip((np.asarray(lv, dtype=np.float32) - 5.0) / 6.0, 0.0, 1.0)


def resample(frame, proj, range_km, n):
    """Reproject the lat/lon level grid to an n x n azimuthal-equidistant
    square spanning +/- range_km. Returns float32 levels (bilinear)."""
    step = 2.0 * range_km / n
    xs = (np.arange(n) + 0.5) * step - range_km
    ys = range_km - (np.arange(n) + 0.5) * step
    gx, gy = np.meshgrid(xs, ys)
    lat, lon = proj.inverse(gx, gy)
    h, w = frame.levels.shape
    lat_min, lon_min, lat_max, lon_max = frame.bbox
    col = (lon - lon_min) / (lon_max - lon_min) * w - 0.5
    row = (lat_max - lat) / (lat_max - lat_min) * h - 0.5
    c0 = np.clip(np.floor(col).astype(np.int32), 0, w - 2)
    r0 = np.clip(np.floor(row).astype(np.int32), 0, h - 2)
    fc = np.clip(col - c0, 0.0, 1.0).astype(np.float32)
    fr = np.clip(row - r0, 0.0, 1.0).astype(np.float32)
    lv = frame.levels.astype(np.float32)
    top = lv[r0, c0] * (1 - fc) + lv[r0, c0 + 1] * fc
    bot = lv[r0 + 1, c0] * (1 - fc) + lv[r0 + 1, c0 + 1] * fc
    return top * (1 - fr) + bot * fr


def echo_image(frame, proj, range_km, n, base, hot):
    """Render a frame as an n x n premultiplied BGRA image (cairo ARGB32) in
    phosphor colours: brightness follows intensity, strong cores burn hot."""
    lv = resample(frame, proj, range_km, n)
    yy, xx = np.mgrid[0:n, 0:n].astype(np.float32)
    rr = np.hypot(xx + 0.5 - n / 2.0, yy + 0.5 - n / 2.0) / (n / 2.0)

    bright = level_brightness(lv).astype(np.float32)
    grain = np.random.default_rng(7).uniform(0.80, 1.0, size=(n, n)).astype(np.float32)
    vignette = 1.0 - 0.30 * np.clip(rr, 0.0, 1.0) ** 3
    edge = np.clip((1.0 - rr) * (n / 2.0) / 1.5, 0.0, 1.0)  # soft rim of the tube
    a = bright * grain * vignette * edge

    heat = level_heat(lv)[..., None]
    rgb = np.asarray(base, np.float32) * (1.0 - heat) + np.asarray(hot, np.float32) * heat

    # phosphor bloom: a soft halo of the base colour around every echo
    glow_src = Image.fromarray((np.clip(a, 0, 1) * 255).astype(np.uint8), "L")
    glow = np.asarray(glow_src.filter(ImageFilter.GaussianBlur(max(2.0, n / 320.0))),
                      dtype=np.float32) / 255.0
    ga = 0.42 * glow * edge
    out_a = a + ga * (1.0 - a)
    out_rgb = rgb * a[..., None] + np.asarray(base, np.float32) * (ga * (1.0 - a))[..., None]

    img = np.empty((n, n, 4), dtype=np.uint8)
    img[..., 0] = np.clip(out_rgb[..., 2] * 255.0 + 0.5, 0, 255)
    img[..., 1] = np.clip(out_rgb[..., 1] * 255.0 + 0.5, 0, 255)
    img[..., 2] = np.clip(out_rgb[..., 0] * 255.0 + 0.5, 0, 255)
    img[..., 3] = np.clip(out_a * 255.0 + 0.5, 0, 255)
    return img
