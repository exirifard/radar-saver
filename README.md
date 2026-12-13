# Radar Saver

A screensaver that pulls the live Weather Canada radar and draws it like a
WWII plan-position-indicator scope: rotating beam, phosphor afterglow, bearing
ring and all. Wide screens also get a clock, the current surface observation,
and a readout of the nearest and strongest echoes.

![The beam sweeping over live radar around Ottawa](samples/sweep.gif)

Built for GNOME on Wayland (Ubuntu), in Python with GTK 4 and Cairo.

## Samples

Each of these is one frame of live data, taken on a December evening.

Rain around Ottawa out to 250 km, on the default green tube:

![Ottawa, green phosphor](samples/ottawa-green.png)

A wet evening on the south coast of British Columbia, 200 km range, amber tube:

![Vancouver, amber phosphor](samples/vancouver-amber.png)

Winnipeg at −8 °C and 400 km range. Below freezing the scope switches to the
snowfall product on its own, and the scale reads in cm/h:

![Winnipeg, blue phosphor, snow mode](samples/winnipeg-blue.png)

`python3 tools/make_samples.py` renders these again with whatever the weather
is doing at the time.

## Install

```sh
./install.sh
```

This adds a `radar-saver` command, a config file, an app-menu entry, and a
systemd user service that starts the saver once you have been idle. It uses
the system Python with `python3-gi`, `python3-gi-cairo`, GTK 4, numpy, Pillow
and requests; the installer checks for them and tells you what to `apt install`
if anything is missing. `./uninstall.sh` removes it again.

## Use

| Command | What it does |
| --- | --- |
| `radar-saver --saver` | Fullscreen saver now. Any key or mouse movement exits. |
| `radar-saver` | Preview in a window. `Esc` quits, `F` toggles fullscreen. |
| `radar-saver --snapshot out.png --size 3440x1440` | Render one frame to a file. |
| `radar-saver --daemon` | The idle watcher the service runs. |

`--lat`, `--lon`, `--range`, `--name` and `--phosphor` override the config for
one run, e.g. `radar-saver --lat 49.28 --lon -123.12 --name VANCOUVER`.

## Configure

Edit `~/.config/radar-saver/config.toml` (see `config.example.toml`): location,
range, beam speed, tube colour, idle time and so on. Location and display
changes apply the next time the saver starts; after changing `[saver]`
settings run `systemctl --user restart radar-saver`.

## How it works

- **Radar**: the North American 1 km composite from MSC GeoMet
  (`geo.weather.gc.ca`, layers `RADAR_1KM_RRAI` / `RADAR_1KM_RSNO`), requested
  in the 14-colour style and decoded back to intensity levels, then reprojected
  so range and bearing from the centre are true. A new scan arrives every
  six minutes; the last one is cached so the scope starts instantly.
- **Observation and warnings**: the nearest site in the MSC `citypageweather`
  feed (`api.weather.gc.ca`).
- **Map**: Natural Earth 1:10m outlines, bundled in
  `radar_saver/assets/basemap.json.gz` (rebuild with `tools/build_basemap.py`).
- **Idle detection**: GNOME on Wayland has no screensaver hook, so the daemon
  asks the compositor (`org.gnome.Mutter.IdleMonitor`) when you go idle. It
  stays away while the session is locked or while something such as a video
  call is holding an idle inhibitor. While the saver is up it keeps the screen
  from blanking.
- **Screen care**: the whole picture wanders up to 12 pixels each way, one
  pixel every few seconds, so the rings and lettering never sit on the same
  pixels for long. Each axis takes about seven and eleven minutes for a round
  trip. Set `drift_px` under `[display]` to change the distance, or to 0 to
  keep the picture still.

On other desktops, run `radar-saver --saver` from that desktop's own idle hook
(for example `swayidle timeout 300 'radar-saver --saver'`).

## Troubleshooting

- `journalctl --user -u radar-saver` shows what the daemon is doing.
- `RADAR_SAVER_DEBUG=1 radar-saver` prints frame rate and CPU use.
- The saver uses GTK's Cairo renderer by default, which is cheap for this kind
  of drawing and does not depend on a working GPU driver. Set `GSK_RENDERER`
  to try another one.

## Credits

Radar and observation data: Environment and Climate Change Canada.
Map data: Natural Earth (public domain).

## License

The code is released under the [MIT License](LICENSE). The radar and
observation data it downloads remain subject to Environment and Climate Change
Canada's own terms of use.
