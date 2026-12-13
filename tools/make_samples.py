#!/usr/bin/env python3
"""Render the sample images used in the README into samples/.

    python3 tools/make_samples.py            # everything
    python3 tools/make_samples.py sweep      # only the animation

Fetches the current radar for each place, so the pictures show whatever the
weather is doing when you run it.
"""
import copy
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from radar_saver import config, data  # noqa: E402
from radar_saver.render import Scope, compose_frame, render_still  # noqa: E402

OUT = ROOT / "samples"

# name, lat, lon, station name, range km, phosphor
STILLS = [
    ("ottawa-green", 45.4215, -75.6972, "", 250, "green"),
    ("vancouver-amber", 49.2827, -123.1207, "VANCOUVER", 200, "amber"),
    ("winnipeg-blue", 49.8951, -97.1384, "WINNIPEG", 400, "blue"),
]


def make_scope(lat, lon, name, range_km, phosphor, side):
    cfg = copy.deepcopy(config.DEFAULTS)     # not the user's own settings
    cfg["location"].update(lat=lat, lon=lon, name=name)
    cfg["radar"]["range_km"] = range_km
    cfg["display"]["phosphor"] = phosphor
    scope = Scope(cfg)
    try:
        scope.set_conditions(data.fetch_conditions(lat, lon))
    except Exception as exc:  # noqa: BLE001 - a sample without conditions is fine
        print(f"  conditions unavailable: {exc}")
    kind = data.choose_kind(cfg["radar"]["precip"], scope.cond)
    scope.resize(side)
    try:
        frame = data.fetch_radar(lat, lon, scope.range, kind, cache=False)
    except Exception as exc:  # noqa: BLE001
        print(f"  radar unavailable: {exc}")
        scope.set_link_error(True)
        return scope
    scope.set_echo(
        data.echo_image(frame, scope.proj, scope.range, scope.n, scope.base, scope.hot), frame)
    print(f"  scan {frame.time}  {frame.kind}  coverage {frame.stats.get('coverage', 0):.1%}")
    return scope


def to_pil(surface):
    w, h = surface.get_width(), surface.get_height()
    return Image.frombuffer("RGBA", (w, h), bytes(surface.get_data()), "raw", "BGRA",
                            surface.get_stride(), 1).convert("RGB")


def stills(width=1720, height=720, oversample=2):
    for name, lat, lon, label, range_km, phosphor in STILLS:
        print(name)
        scope = make_scope(lat, lon, label, range_km, phosphor, height * oversample)
        img = to_pil(render_still(scope, width * oversample, height * oversample))
        img = img.resize((width, height), Image.LANCZOS)
        img.save(OUT / f"{name}.png", optimize=True)


def sweep(width=1004, height=420, fps=15, oversample=2):
    """One seamless turn of the beam as a looping GIF."""
    print("sweep")
    name, lat, lon, label, range_km, phosphor = STILLS[0]
    W, H = width * oversample, height * oversample
    scope = make_scope(lat, lon, label, range_km, phosphor, H)
    count = round(scope.sweep * fps)
    sub = 4                                   # simulation steps per stored frame
    dt = scope.sweep / (count * sub)
    step = 0
    for _ in range(4 * count * sub):          # let the afterglow settle
        scope.advance(scope.angle_at(step * dt), dt)
        step += 1
    frames = []
    start = int(time.time())                  # so the clock ticks with the beam
    for i in range(count):
        for _ in range(sub):
            scope.advance(scope.angle_at(step * dt), dt)
            step += 1
        img = to_pil(compose_frame(scope, W, H, scope.angle_at((step - 1) * dt),
                                   now=start + i / fps))
        frames.append(img.resize((width, height), Image.LANCZOS))
    # One shared palette, so colours do not shimmer from frame to frame.
    sheet = Image.new("RGB", (width, height * 4))
    for i in range(4):
        sheet.paste(frames[i * count // 4], (0, i * height))
    palette = sheet.quantize(colors=255, method=Image.Quantize.MEDIANCUT)
    quantised = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in frames]
    path = OUT / "sweep.gif"
    quantised[0].save(path, save_all=True, append_images=quantised[1:],
                      duration=round(1000 / fps), loop=0, optimize=False, disposal=1)
    print(f"  {count} frames, {path.stat().st_size / 1e6:.1f} MB")


def main(argv):
    OUT.mkdir(exist_ok=True)
    what = set(argv) or {"stills", "sweep"}
    unknown = what - {"stills", "sweep"}
    if unknown:
        sys.exit(f"unknown sample: {', '.join(sorted(unknown))} (choose stills, sweep)")
    if "stills" in what:
        stills()
    if "sweep" in what:
        sweep()


if __name__ == "__main__":
    main(sys.argv[1:])
