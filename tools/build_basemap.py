#!/usr/bin/env python3
"""Build radar_saver/assets/basemap.json.gz from Natural Earth 1:10m GeoJSON.

Usage:
    python3 tools/build_basemap.py <dir-with-natural-earth-geojson> [output]

The input directory needs these files from
https://github.com/nvkelso/natural-earth-vector/tree/master/geojson :

    ne_10m_coastline.geojson
    ne_10m_lakes.geojson
    ne_10m_admin_1_states_provinces_lines.geojson
    ne_10m_admin_0_boundary_lines_land.geojson
    ne_10m_rivers_lake_centerlines.geojson
    ne_10m_populated_places_simple.geojson

Everything is clipped to the area the North American radar composite covers
that matters for Canada, cut into short chunks (so the saver can cheaply
discard anything outside its range circle) and rounded to ~100 m.
"""
import gzip
import json
import os
import sys

# lon_min, lat_min, lon_max, lat_max
BBOX = (-172.0, 36.0, -48.0, 85.0)
CHUNK = 160  # max vertices per stored polyline
DECIMALS = 3


def inside(pt):
    return BBOX[0] <= pt[0] <= BBOX[2] and BBOX[1] <= pt[1] <= BBOX[3]


def lines_of(geom):
    """Yield every linestring / ring of a GeoJSON geometry as a point list."""
    if geom is None:
        return
    t, c = geom["type"], geom["coordinates"]
    if t == "LineString":
        yield c
    elif t in ("MultiLineString", "Polygon"):
        yield from c
    elif t == "MultiPolygon":
        for poly in c:
            yield from poly


def clip_runs(line):
    """Split a polyline into the runs that fall inside BBOX."""
    run = []
    for pt in line:
        if inside(pt):
            run.append(pt)
        else:
            if len(run) > 1:
                yield run
            run = []
    if len(run) > 1:
        yield run


def thin(run):
    """Round coordinates and drop consecutive duplicates."""
    out = []
    last = None
    for lon, lat, *_ in run:
        p = (round(lon, DECIMALS), round(lat, DECIMALS))
        if p != last:
            out.append(p)
            last = p
    return out


def chunks(run):
    i = 0
    while i < len(run) - 1:
        part = run[i:i + CHUNK]
        if len(part) > 1:
            yield part
        i += CHUNK - 1  # share one vertex so chunks stay joined


def pack(part):
    lons = [p[0] for p in part]
    lats = [p[1] for p in part]
    flat = [v for p in part for v in p]
    return [[min(lons), min(lats), max(lons), max(lats)], flat]


def layer(path, keep=lambda props: True):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    out = []
    for feat in data["features"]:
        props = {k.lower(): v for k, v in (feat.get("properties") or {}).items()}
        if not keep(props):
            continue
        for line in lines_of(feat.get("geometry")):
            for run in clip_runs(line):
                run = thin(run)
                for part in chunks(run):
                    out.append(pack(part))
    return out


def cities(path):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    out = []
    for feat in data["features"]:
        p = feat["properties"]
        lon, lat = feat["geometry"]["coordinates"][:2]
        if not inside((lon, lat)):
            continue
        name = p.get("name") or p.get("nameascii")
        if not name:
            continue
        out.append([name, round(lat, 4), round(lon, 4), int(p.get("pop_max") or 0)])
    out.sort(key=lambda c: -c[3])
    return out


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    src = sys.argv[1]
    here = os.path.dirname(os.path.abspath(__file__))
    dst = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
        here, "..", "radar_saver", "assets", "basemap.json.gz")

    def p(name):
        return os.path.join(src, name + ".geojson")

    base = {
        "coast": layer(p("ne_10m_coastline")),
        "lakes": layer(p("ne_10m_lakes")),
        "borders": layer(p("ne_10m_admin_1_states_provinces_lines"),
                         lambda pr: pr.get("adm0_a3") in ("CAN", "USA"))
                   + layer(p("ne_10m_admin_0_boundary_lines_land")),
        "rivers": layer(p("ne_10m_rivers_lake_centerlines"),
                        lambda pr: (pr.get("scalerank") or 99) <= 7),
        "cities": cities(p("ne_10m_populated_places_simple")),
    }
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    raw = json.dumps(base, separators=(",", ":")).encode()
    with gzip.open(dst, "wb", compresslevel=9) as fh:
        fh.write(raw)
    for k, v in base.items():
        print(f"{k:8s} {len(v):6d} items")
    print(f"wrote {dst}  ({os.path.getsize(dst) / 1e6:.2f} MB, {len(raw) / 1e6:.1f} MB raw)")


if __name__ == "__main__":
    main()
