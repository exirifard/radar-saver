"""The GTK4 window: a preview window or the fullscreen screensaver."""
import math
import os
import signal
import threading
import time

import cairo
import gi

# Everything here is drawn with cairo anyway, so GTK's plain cairo renderer is
# the cheapest way to get it on screen -- and it stays cheap when the GPU
# driver is missing or broken (GTK would otherwise fall back to a software
# GL/Vulkan stack that burns several CPU cores). Set GSK_RENDERER to override.
os.environ.setdefault("GSK_RENDERER", "cairo")

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gsk", "4.0")
from gi.repository import Gdk, Gio, GLib, Graphene, Gsk, Gtk  # noqa: E402

from . import data  # noqa: E402
from .render import Scope  # noqa: E402

CSS = b"window { background: #000; }"
GRACE = 1.0          # seconds after start during which input does not dismiss
MOVE_PX = 14         # pointer travel that counts as "the user is back"


class Feed(threading.Thread):
    """Background downloads. Results are handed to the GTK thread."""

    def __init__(self, cfg, scope, deliver):
        super().__init__(daemon=True, name="radar-feed")
        self.cfg, self.scope, self.deliver = cfg, scope, deliver
        self.wake = threading.Event()
        self.stopping = False
        self.frame = None
        self.built_n = 0

    def rebuild(self):
        """The scope changed size: re-render the current frame for it."""
        self.wake.set()

    def stop(self):
        self.stopping = True
        self.wake.set()

    def _build(self):
        n = self.scope.n
        if self.frame is None or n == 0:
            return
        img = data.echo_image(self.frame, self.scope.proj, self.scope.range, n,
                              self.scope.base, self.scope.hot)
        self.built_n = n
        self.deliver("echo", (img, self.frame))

    def run(self):
        loc, radar = self.cfg["location"], self.cfg["radar"]
        lat, lon, rng = loc["lat"], loc["lon"], float(radar["range_km"])
        period = max(1.0, float(radar["refresh_minutes"])) * 60.0
        while self.scope.n == 0 and not self.stopping:   # wait for the first layout
            self.wake.wait(0.05)
            self.wake.clear()
        self.frame = data.load_cached_radar(lat, lon, rng)
        self._build()
        cond = None
        next_fetch = 0.0
        while not self.stopping:
            if time.monotonic() >= next_fetch:
                ok = True
                try:
                    cond = data.fetch_conditions(lat, lon) or cond
                    self.deliver("cond", cond)
                except Exception as exc:  # noqa: BLE001 - network errors are routine
                    print(f"radar-saver: conditions: {exc}")
                try:
                    kind = data.choose_kind(radar["precip"], cond)
                    frame = data.fetch_radar(lat, lon, rng, kind)
                    changed = (self.frame is None or frame.time != self.frame.time
                               or frame.kind != self.frame.kind or frame.time is None)
                    self.frame = frame
                    if changed:
                        self.built_n = 0
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    print(f"radar-saver: radar: {exc}")
                self.deliver("link", not ok)
                next_fetch = time.monotonic() + (period if ok else 30.0)
            if self.built_n != self.scope.n:
                self._build()
            self.wake.wait(max(0.5, min(5.0, next_fetch - time.monotonic())))
            self.wake.clear()


def _texture(surface):
    surface.flush()
    payload = GLib.Bytes.new(bytes(surface.get_data()))
    return Gdk.MemoryTexture.new(surface.get_width(), surface.get_height(),
                                 Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED, payload,
                                 surface.get_stride())


DRIFT_PERIODS = (431.0, 677.0)   # seconds for one trip there and back, x and y


def drift_offset(amp, t):
    """Where the picture sits at time t: whole pixels within +/- amp each way.

    Each axis moves back and forth at a steady rate, so every position gets
    the same share of the time, and the two periods differ so the path
    covers the whole square rather than retracing one line. Driven by the
    wall clock, so the saver does not begin at the same spot every time."""
    if amp <= 0:
        return 0, 0
    out = []
    for period, phase in zip(DRIFT_PERIODS, (0.0, 0.25)):
        p = (t / period + phase) % 1.0
        out.append(round(amp * (4.0 * abs(p - 0.5) - 1.0)))
    return out[0], out[1]


class ScopeWidget(Gtk.Widget):
    """Draws the scope every frame; the side panels are cached textures."""

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self.scope = Scope(cfg)
        self.feed = Feed(cfg, self.scope, self._deliver)
        self.fps = float(cfg["display"]["fps"])
        self.set_hexpand(True)
        self.set_vexpand(True)
        self._t0 = None
        self._last = None
        self._due = 0.0
        self._angle = 0.0
        self._layout = None      # (width, height, scale)
        self._drift = 0          # how far the picture may wander, device pixels
        self._offset = (0, 0)    # where it is now
        # Cached render nodes. GTK only repaints where the node tree changed,
        # and a node object that is reused counts as unchanged.
        self._left = self._right = None
        self._left_key = self._right_key = None
        self._panels = False
        self._key = None         # the whole tube at the last full refresh
        self._key_angle = 0.0
        self._key_state = None
        self._delta = None       # the box the beam has changed since then
        self._cairo_nodes = True
        self._debug = bool(os.environ.get("RADAR_SAVER_DEBUG"))
        self._stat = [0, 0.0, 0.0, 0.0]   # frames, tick seconds, draw seconds, since
        self._cpu0 = 0.0
        self.add_tick_callback(self._tick)
        self.feed.start()

    # -- data arriving from the feed thread
    def _deliver(self, what, payload):
        GLib.idle_add(self._apply, what, payload)

    def _apply(self, what, payload):
        if what == "echo":
            img, frame = payload
            if not self.scope.set_echo(img, frame):
                self.feed.rebuild()
        elif what == "cond":
            self.scope.set_conditions(payload)
        elif what == "link":
            self.scope.set_link_error(payload)
        return GLib.SOURCE_REMOVE

    # -- layout
    def _scale(self):
        native = self.get_native()
        surface = native.get_surface() if native else None
        if surface is not None and hasattr(surface, "get_scale"):
            return float(surface.get_scale())
        return float(self.get_scale_factor())

    def _check_layout(self):
        w, h, s = self.get_width(), self.get_height(), self._scale()
        if w <= 0 or h <= 0 or (w, h, s) == self._layout:
            return
        self._layout = (w, h, s)
        native = self.get_native()
        renderer = native.get_renderer() if native else None
        self._cairo_nodes = renderer is None or "Cairo" in type(renderer).__name__
        side = round(min(w, h) * s)
        # The scope gives up a margin so it can wander without being cut off.
        self._drift = min(self.cfg["display"]["drift_px"], side // 50)
        if self.scope.resize(side - 2 * self._drift):
            self.feed.rebuild()
        self._left_key = self._right_key = None
        self._key = self._delta = None

    def _node(self, surface, x, y):
        """Wrap a finished image (device pixels, placed at widget position
        x, y in device pixels) in a render node. The cairo renderer copies
        straight from the image, clipped to what needs repainting; GPU
        renderers get a texture, which they upload once and keep."""
        s = self._layout[2]
        rect = Graphene.Rect().init(x / s, y / s, surface.get_width() / s,
                                    surface.get_height() / s)
        if not self._cairo_nodes:
            return Gsk.TextureNode.new(_texture(surface), rect)
        node = Gsk.CairoNode.new(rect)
        cr = node.get_draw_context()
        cr.scale(1.0 / s, 1.0 / s)
        cr.set_source_surface(surface, x, y)
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.rectangle(x, y, surface.get_width(), surface.get_height())
        cr.fill()
        del cr
        return node

    def _panel_node(self, rows, pw, ph, x):
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, pw, ph)
        cr = cairo.Context(surf)
        cr.set_source_rgb(0, 0, 0)
        cr.paint()
        ok = self.scope.draw_panel(cr, pw, ph, rows, self.scope.S / 1440.0)
        dx, dy = self._offset
        return self._node(surf, x + dx, dy) if ok else None

    def _refresh_panels(self):
        w, h, s = self._layout
        side = min(w, h)
        pw, ph = int((w - side) / 2 * s), int(h * s)
        if not self.cfg["display"]["show_panels"] or pw < 40:
            self._left = self._right = None
            self._panels = False
            return
        now = time.time()
        key = (int(now), self.scope.version, pw, ph)
        if key != self._left_key:
            self._left_key = key
            self._left = self._panel_node(self.scope.left_rows(now), pw, ph, 0)
        key = (int(now // 30), self.scope.version, pw, ph)
        if key != self._right_key:
            self._right_key = key
            self._right = self._panel_node(self.scope.right_rows(now), pw, ph,
                                           int(w * s) - pw)
        self._panels = self._left is not None

    def _refresh_scope(self, faded):
        """Prepare this frame's textures. The whole tube is only re-rendered
        when the afterglow dims a step (a few times a second); in between,
        just the box around the wedge the beam has crossed is redrawn."""
        scope = self.scope
        side = scope.S
        lw, lh, ls = self._layout
        ox = int((lw * ls - side) / 2) + self._offset[0]
        oy = int((lh * ls - side) / 2) + self._offset[1]
        labels = not self._panels
        state = (scope.serial, self._panels, int(time.time()) if labels else 0)
        if faded or self._key is None or state != self._key_state:
            surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, side, side)
            cr = cairo.Context(surf)
            scope.draw_face(cr)
            if labels:
                scope.draw_corner_labels(cr)
            self._key = self._node(surf, ox, oy)
            self._key_angle = self._angle
            self._key_state = state
        x, y, w, h = scope.sector_bbox(self._key_angle - scope.BEAM_TRAIL, self._angle)
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        cr = cairo.Context(surf)
        cr.translate(-x, -y)
        scope.draw_face(cr)
        if labels:
            scope.draw_corner_labels(cr)
        scope.draw_beam(cr, self._angle)
        self._delta = self._node(surf, ox + x, oy + y)

    # -- animation
    def _tick(self, _widget, clock):
        now = clock.get_frame_time() / 1e6
        self._check_layout()
        if self._layout is None:
            return GLib.SOURCE_CONTINUE
        if self.fps > 0:
            if now + 0.001 < self._due:
                return GLib.SOURCE_CONTINUE
            period = 1.0 / self.fps
            self._due = self._due + period if now - self._due < period else now + period
        if self._t0 is None:
            self._t0 = self._last = now
        started = time.perf_counter()
        self._angle = self.scope.angle_at(now - self._t0)
        faded = self.scope.advance(self._angle, now - self._last)
        self._last = now
        offset = drift_offset(self._drift, time.time())
        if offset != self._offset:           # a one-pixel step every few seconds
            self._offset = offset
            self._left_key = self._right_key = None
            self._key = None
        self._refresh_panels()
        self._refresh_scope(faded)
        self.queue_draw()
        if self._debug:
            st = self._stat
            st[0] += 1
            st[1] += time.perf_counter() - started
            if now - st[3] >= 2.0:
                if st[3]:
                    cpu = time.process_time()
                    load = (cpu - self._cpu0) / (now - st[3]) * 100.0
                    self._cpu0 = cpu
                    print(f"radar-saver: {st[0] / (now - st[3]):.1f} fps  cpu {load:.0f}%  "
                          f"tick {st[1] / st[0] * 1000:.2f} ms  "
                          f"draw {st[2] / st[0] * 1000:.2f} ms  "
                          f"scope {self.scope.S}px  panels {self._panels}  "
                          f"drift {self._offset[0]:+d},{self._offset[1]:+d}  "
                          f"link {self.scope.link_state()[0]}", flush=True)
                else:
                    self._cpu0 = time.process_time()
                self._stat = [0, 0.0, 0.0, now]
        return GLib.SOURCE_CONTINUE

    def do_snapshot(self, snapshot):
        started = time.perf_counter()
        for node in (self._left if self._panels else None,
                     self._right if self._panels else None, self._key, self._delta):
            if node is not None:
                snapshot.append_node(node)
        self._stat[2] += time.perf_counter() - started


class SaverApp(Gtk.Application):
    def __init__(self, cfg, saver, seconds):
        super().__init__(
            application_id="org.radarsaver.Saver" if saver else "org.radarsaver.Preview",
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS if saver
            else Gio.ApplicationFlags.NON_UNIQUE)
        self.cfg, self.saver, self.seconds = cfg, saver, seconds
        self.window = None
        self.widget = None
        self._started = 0.0
        self._pointer0 = None
        self._idle_proxy = None
        self._idle_last = None

    # -- lifecycle
    def do_activate(self):
        if self.window is not None:
            self.window.present()
            return
        display = Gdk.Display.get_default()
        if display is None:
            print("radar-saver: no display to draw on", flush=True)
            self.quit()
            return
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.widget = ScopeWidget(self.cfg)
        self.window = Gtk.ApplicationWindow(application=self, title="Radar Saver")
        self.window.set_child(self.widget)
        self.window.set_default_size(1500, 720)
        self._started = time.monotonic()

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.window.add_controller(keys)

        if self.saver:
            self._setup_saver(display)
        self.window.present()
        if self.seconds > 0:
            GLib.timeout_add(int(self.seconds * 1000), self._quit)
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self._quit)

    def do_shutdown(self):
        if self.widget is not None:
            self.widget.feed.stop()
        Gtk.Application.do_shutdown(self)

    def _quit(self, *_args):
        self.quit()
        return GLib.SOURCE_REMOVE

    # -- screensaver behaviour
    def _setup_saver(self, display):
        monitors = display.get_monitors()
        count = monitors.get_n_items()
        want = self.cfg["display"]["monitor"]
        main = want if 0 <= want < count else 0
        for i in range(count):
            if i == main:
                continue
            blank = Gtk.ApplicationWindow(application=self, title="Radar Saver")
            blank.set_cursor(Gdk.Cursor.new_from_name("none"))
            self._dismiss_on_input(blank)
            blank.fullscreen_on_monitor(monitors.get_item(i))
            blank.present()
        self.window.set_decorated(False)
        self.window.set_cursor(Gdk.Cursor.new_from_name("none"))
        self._dismiss_on_input(self.window)
        if count:
            self.window.fullscreen_on_monitor(monitors.get_item(main))
        else:
            self.window.fullscreen()
        # keep GNOME from blanking the screen underneath us
        self.inhibit(self.window, Gtk.ApplicationInhibitFlags.IDLE, "Radar screensaver")
        self._watch_idle_time()
        limit = float(self.cfg["saver"]["max_minutes"])
        if limit > 0:
            GLib.timeout_add_seconds(int(limit * 60), self._time_up)

    def _dismiss_on_input(self, window):
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        window.add_controller(motion)
        click = Gtk.GestureClick()
        click.set_button(0)
        click.connect("pressed", lambda *_: self._dismiss("click"))
        window.add_controller(click)
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.BOTH_AXES)
        scroll.connect("scroll", lambda *_: self._dismiss("scroll"))
        window.add_controller(scroll)
        if window is not self.window:
            keys = Gtk.EventControllerKey()
            keys.connect("key-pressed", self._on_key)
            window.add_controller(keys)

    def _armed(self):
        return time.monotonic() - self._started > GRACE

    def _dismiss(self, why="input"):
        if self._armed():
            if os.environ.get("RADAR_SAVER_DEBUG"):
                print(f"radar-saver: dismissed by {why}", flush=True)
            self.quit()

    def _on_motion(self, _ctl, x, y):
        if not self._armed():
            self._pointer0 = None
            return
        if self._pointer0 is None:
            self._pointer0 = (x, y)
        elif math.hypot(x - self._pointer0[0], y - self._pointer0[1]) > MOVE_PX:
            self._dismiss("pointer movement")

    def _on_key(self, _ctl, keyval, _code, _state):
        if self.saver:
            self._dismiss("key press")
            return True
        if keyval in (Gdk.KEY_Escape, Gdk.KEY_q, Gdk.KEY_Q):
            self.quit()
        elif keyval in (Gdk.KEY_f, Gdk.KEY_F, Gdk.KEY_F11):
            if self.window.is_fullscreen():
                self.window.unfullscreen()
            else:
                self.window.fullscreen()
        return True

    def _watch_idle_time(self):
        """Second line of defence: ask the compositor how long the user has
        been idle, in case the window never receives the input itself."""
        try:
            self._idle_proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES, None,
                "org.gnome.Mutter.IdleMonitor", "/org/gnome/Mutter/IdleMonitor/Core",
                "org.gnome.Mutter.IdleMonitor", None)
        except GLib.Error:
            return
        GLib.timeout_add(400, self._poll_idle)

    def _poll_idle(self):
        try:
            idle = self._idle_proxy.call_sync(
                "GetIdletime", None, Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
        except GLib.Error:
            return GLib.SOURCE_REMOVE
        if self._armed() and self._idle_last is not None and idle + 200 < self._idle_last:
            self._dismiss("activity seen by the compositor")
            return GLib.SOURCE_REMOVE
        self._idle_last = idle
        return GLib.SOURCE_CONTINUE

    def _time_up(self):
        if self.cfg["saver"]["lock_when_done"]:
            try:
                Gio.DBusProxy.new_for_bus_sync(
                    Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES, None,
                    "org.gnome.ScreenSaver", "/org/gnome/ScreenSaver",
                    "org.gnome.ScreenSaver", None,
                ).call_sync("Lock", None, Gio.DBusCallFlags.NONE, 3000, None)
            except GLib.Error as exc:
                print(f"radar-saver: could not lock the session: {exc.message}")
        self.quit()
        return GLib.SOURCE_REMOVE


def run_app(cfg, saver=False, seconds=0):
    app = SaverApp(cfg, saver, seconds)
    return app.run([])
