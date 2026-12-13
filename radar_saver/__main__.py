"""Command line entry point:  python3 -m radar_saver [options]"""
import argparse
import sys
import time

from . import __version__, config


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="radar-saver",
        description="Live Weather Canada radar drawn as a WWII-style PPI scope.")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--window", action="store_true",
                      help="preview in a normal window (default)")
    mode.add_argument("--saver", action="store_true",
                      help="fullscreen screensaver: any key or mouse movement exits")
    mode.add_argument("--daemon", action="store_true",
                      help="wait in the background and start the saver when idle")
    mode.add_argument("--snapshot", metavar="FILE.png",
                      help="render one frame to a PNG file and exit")
    p.add_argument("--size", default="1920x1080", metavar="WxH",
                   help="image size for --snapshot (default 1920x1080)")
    p.add_argument("--config", metavar="PATH", help=f"config file (default {config.CONFIG_PATH})")
    p.add_argument("--lat", type=float, help="override latitude")
    p.add_argument("--lon", type=float, help="override longitude")
    p.add_argument("--name", help="override the station name shown")
    p.add_argument("--range", type=float, dest="range_km", help="override range in km")
    p.add_argument("--phosphor", choices=sorted(config.PHOSPHORS), help="override tube colour")
    p.add_argument("--seconds", type=float, default=0,
                   help="exit by itself after this many seconds (for testing)")
    p.add_argument("--version", action="version", version=f"radar-saver {__version__}")
    return p.parse_args(argv)


def load_config(args):
    cfg = config.load(args.config)
    if args.lat is not None:
        cfg["location"]["lat"] = args.lat
    if args.lon is not None:
        cfg["location"]["lon"] = args.lon
    if args.name is not None:
        cfg["location"]["name"] = args.name
    if args.range_km is not None:
        cfg["radar"]["range_km"] = max(20, min(2000, args.range_km))
    if args.phosphor:
        cfg["display"]["phosphor"] = args.phosphor
    return cfg


def snapshot(cfg, path, size):
    from . import data
    from .render import Scope, render_still
    try:
        width, height = (int(v) for v in size.lower().split("x"))
    except ValueError:
        sys.exit("--size must look like 1920x1080")
    scope = Scope(cfg)
    loc = cfg["location"]
    t0 = time.time()
    try:
        scope.set_conditions(data.fetch_conditions(loc["lat"], loc["lon"]))
    except Exception as exc:  # noqa: BLE001 - report and carry on without it
        print(f"conditions unavailable: {exc}")
    kind = data.choose_kind(cfg["radar"]["precip"], scope.cond)
    frame = None
    try:
        frame = data.fetch_radar(loc["lat"], loc["lon"], scope.range, kind)
    except Exception as exc:  # noqa: BLE001
        print(f"radar unavailable: {exc}")
        scope.set_link_error(True)
    t1 = time.time()
    scope.resize(min(width, height))
    if frame is not None:
        img = data.echo_image(frame, scope.proj, scope.range, scope.n, scope.base, scope.hot)
        scope.set_echo(img, frame)
    t2 = time.time()
    surf = render_still(scope, width, height)
    t3 = time.time()
    surf.write_to_png(path)
    print(f"wrote {path} ({width}x{height})  fetch {t1 - t0:.2f}s  build {t2 - t1:.2f}s  "
          f"render {t3 - t2:.2f}s")
    if frame is not None:
        print(f"scan {frame.time}  kind {frame.kind}  stats {frame.stats}")


def main(argv=None):
    args = parse_args(argv)
    cfg = load_config(args)
    if args.snapshot:
        snapshot(cfg, args.snapshot, args.size)
        return 0
    if args.daemon:
        from .daemon import run_daemon
        return run_daemon(cfg, args.config)
    from .app import run_app
    return run_app(cfg, saver=args.saver, seconds=args.seconds)


if __name__ == "__main__":
    sys.exit(main())
