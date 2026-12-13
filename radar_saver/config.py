"""Configuration: defaults, overridden by ~/.config/radar-saver/config.toml."""
import copy
import os
import tomllib

CONFIG_DIR = os.path.join(
    os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "radar-saver")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.toml")
CACHE_DIR = os.path.join(
    os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "radar-saver")

DEFAULTS = {
    "location": {
        "name": "",          # blank = use the name of the nearest Weather Canada site
        "lat": 45.4215,      # Ottawa
        "lon": -75.6972,
    },
    "radar": {
        "range_km": 250,     # radius of the scope
        "precip": "auto",    # auto | rain | snow   (auto: snow at or below 0 C)
        "refresh_minutes": 3,
    },
    "display": {
        "sweep_seconds": 6.0,    # time for one full rotation of the beam
        "fps": 60,               # 0 = every monitor refresh
        "phosphor": "green",     # green | amber | blue | white
        "persistence": 3.0,      # afterglow half-life in seconds
        "floor": 0.34,           # brightness echoes keep after the glow has faded (0-1)
        "show_map": True,
        "show_cities": True,
        "show_panels": True,
        "drift_px": 12,          # slow wander of the whole picture, +/- pixels (0 = off)
        "monitor": -1,           # -1 = first monitor, otherwise monitor index
    },
    "saver": {
        "idle_minutes": 5,       # start after this long without input
        "max_minutes": 0,        # stop after this long (0 = run until input)
        "lock_when_done": False,  # lock the session when max_minutes is reached
        "respect_inhibitors": True,  # don't start while a video/call blocks idle
    },
}

PHOSPHORS = {
    # name: (base colour, "hot" colour that strong echoes burn towards)
    "green": ((0.22, 1.00, 0.38), (0.86, 1.00, 0.78)),
    "amber": ((1.00, 0.62, 0.10), (1.00, 0.93, 0.70)),
    "blue": ((0.30, 0.72, 1.00), (0.85, 0.96, 1.00)),
    "white": ((0.82, 0.90, 0.86), (1.00, 1.00, 1.00)),
}


def load(path=None):
    """Return the merged configuration dict. Unknown keys are ignored."""
    cfg = copy.deepcopy(DEFAULTS)
    path = path or CONFIG_PATH
    try:
        with open(path, "rb") as fh:
            user = tomllib.load(fh)
    except FileNotFoundError:
        return cfg
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"radar-saver: ignoring {path}: {exc}")
        return cfg
    for section, values in user.items():
        if section in cfg and isinstance(values, dict):
            for key, value in values.items():
                if key in cfg[section]:
                    want = type(cfg[section][key])
                    if want is float and isinstance(value, int):
                        value = float(value)
                    if want is int and isinstance(value, float):
                        value = int(value)
                    if isinstance(value, want):
                        cfg[section][key] = value
                    else:
                        print(f"radar-saver: {section}.{key} should be {want.__name__}; "
                              "using default")
    cfg["radar"]["range_km"] = max(20, min(2000, cfg["radar"]["range_km"]))
    cfg["display"]["sweep_seconds"] = max(1.0, cfg["display"]["sweep_seconds"])
    cfg["display"]["floor"] = max(0.0, min(1.0, cfg["display"]["floor"]))
    cfg["display"]["drift_px"] = max(0, min(64, cfg["display"]["drift_px"]))
    if cfg["display"]["phosphor"] not in PHOSPHORS:
        cfg["display"]["phosphor"] = "green"
    if cfg["radar"]["precip"] not in ("auto", "rain", "snow"):
        cfg["radar"]["precip"] = "auto"
    return cfg
