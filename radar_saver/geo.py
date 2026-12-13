"""Azimuthal-equidistant projection (true range and bearing from the centre)
and the bundled Natural Earth basemap."""
import gzip
import json
import math
import os

import numpy as np

R_EARTH = 6371.0088  # km

ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")


class AzEq:
    """Azimuthal equidistant projection centred on (lat0, lon0).

    Coordinates are kilometres east (x) and north (y) of the centre, so the
    distance of a projected point from the origin is its great-circle range
    and its angle is its true bearing -- exactly what a PPI scope shows.
    """

    def __init__(self, lat0, lon0):
        self.lat0 = float(lat0)
        self.lon0 = float(lon0)
        self._p0 = math.radians(lat0)
        self._l0 = math.radians(lon0)
        self._s0 = math.sin(self._p0)
        self._c0 = math.cos(self._p0)

    def forward(self, lat, lon):
        p = np.radians(np.asarray(lat, dtype=np.float64))
        dl = np.radians(np.asarray(lon, dtype=np.float64)) - self._l0
        sp, cp = np.sin(p), np.cos(p)
        cdl = np.cos(dl)
        cos_c = np.clip(self._s0 * sp + self._c0 * cp * cdl, -1.0, 1.0)
        c = np.arccos(cos_c)
        sin_c = np.sin(c)
        k = np.where(sin_c < 1e-12, 1.0, c / np.where(sin_c < 1e-12, 1.0, sin_c))
        x = R_EARTH * k * cp * np.sin(dl)
        y = R_EARTH * k * (self._c0 * sp - self._s0 * cp * cdl)
        return x, y

    def inverse(self, x, y):
        x = np.asarray(x, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64)
        rho = np.hypot(x, y)
        c = rho / R_EARTH
        sin_c, cos_c = np.sin(c), np.cos(c)
        safe = np.where(rho < 1e-9, 1.0, rho)
        lat = np.arcsin(np.clip(cos_c * self._s0 + y * sin_c * self._c0 / safe, -1.0, 1.0))
        lon = self._l0 + np.arctan2(x * sin_c, safe * self._c0 * cos_c - y * self._s0 * sin_c)
        lat = np.where(rho < 1e-9, self._p0, lat)
        lon = np.where(rho < 1e-9, self._l0, lon)
        return np.degrees(lat), np.degrees(lon)

    def bbox(self, range_km, margin=0.04):
        """(lat_min, lon_min, lat_max, lon_max) enclosing the range circle."""
        b = np.radians(np.arange(0.0, 360.0, 1.0))
        lat, lon = self.inverse(range_km * np.sin(b), range_km * np.cos(b))
        dlat = (lat.max() - lat.min()) * margin
        dlon = (lon.max() - lon.min()) * margin
        return (max(-89.9, float(lat.min() - dlat)), float(lon.min() - dlon),
                min(89.9, float(lat.max() + dlat)), float(lon.max() + dlon))


def bearing_range(x, y):
    """Bearing (deg clockwise from north) and range (km) of an x/y offset."""
    return (math.degrees(math.atan2(x, y)) % 360.0, math.hypot(x, y))


_basemap = None


def load_basemap():
    """Load the bundled basemap once: line layers + cities."""
    global _basemap
    if _basemap is None:
        path = os.path.join(ASSETS, "basemap.json.gz")
        try:
            with gzip.open(path, "rb") as fh:
                _basemap = json.loads(fh.read())
        except (OSError, ValueError) as exc:
            print(f"radar-saver: no basemap ({exc}); the scope will have no map outlines")
            _basemap = {"coast": [], "lakes": [], "borders": [], "rivers": [], "cities": []}
    return _basemap


def project_lines(layer, proj, range_km, bbox):
    """Project every chunk of a basemap layer that may touch the range circle.

    Returns a list of (x_km, y_km) numpy array pairs.
    """
    lat_min, lon_min, lat_max, lon_max = bbox
    out = []
    limit = range_km * 1.05
    for (w, s, e, n), flat in layer:
        if e < lon_min or w > lon_max or n < lat_min or s > lat_max:
            continue
        arr = np.asarray(flat, dtype=np.float64).reshape(-1, 2)
        x, y = proj.forward(arr[:, 1], arr[:, 0])
        if np.hypot(x, y).min() > limit:
            continue
        out.append((x, y))
    return out
