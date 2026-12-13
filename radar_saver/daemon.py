"""Idle watcher for GNOME: starts the saver after N minutes without input.

GNOME on Wayland has no screensaver hook, so this asks the compositor
(org.gnome.Mutter.IdleMonitor) to tell us when the user has gone idle. The
saver closes itself on the first key press or mouse movement.
"""
import os
import signal
import subprocess
import sys

from gi.repository import Gio, GLib

RETRY_SECONDS = 30


def _proxy(name, path, iface):
    return Gio.DBusProxy.new_for_bus_sync(
        Gio.BusType.SESSION, Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES, None,
        name, path, iface, None)


class Daemon:
    def __init__(self, cfg, config_path=None):
        self.cfg = cfg
        self.config_path = config_path
        self.idle_ms = int(max(0.25, float(cfg["saver"]["idle_minutes"])) * 60_000)
        self.child = None
        self.retry_id = 0
        self.loop = GLib.MainLoop()
        self.monitor = _proxy("org.gnome.Mutter.IdleMonitor",
                              "/org/gnome/Mutter/IdleMonitor/Core",
                              "org.gnome.Mutter.IdleMonitor")
        self.monitor.connect("g-signal", self._on_signal)
        self.watch = self.monitor.call_sync(
            "AddIdleWatch", GLib.Variant("(t)", (self.idle_ms,)),
            Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]

    # -- queries
    def _bool_call(self, name, path, iface, method, args=None):
        try:
            return bool(_proxy(name, path, iface).call_sync(
                method, args, Gio.DBusCallFlags.NONE, 3000, None).unpack()[0])
        except GLib.Error:
            return False

    def locked(self):
        return self._bool_call("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver",
                               "org.gnome.ScreenSaver", "GetActive")

    def inhibited(self):
        # 8 = "inhibit the session being marked as idle" (video players, calls...)
        return self._bool_call("org.gnome.SessionManager", "/org/gnome/SessionManager",
                               "org.gnome.SessionManager", "IsInhibited",
                               GLib.Variant("(u)", (8,)))

    def idle_time_ms(self):
        try:
            return self.monitor.call_sync(
                "GetIdletime", None, Gio.DBusCallFlags.NONE, 3000, None).unpack()[0]
        except GLib.Error:
            return 0

    def running(self):
        return self.child is not None and self.child.poll() is None

    # -- actions
    def _on_signal(self, _proxy_obj, _sender, name, params):
        if name == "WatchFired" and params.unpack()[0] == self.watch:
            self.try_start()

    def try_start(self):
        if self.running() or self.locked():
            return
        if self.cfg["saver"]["respect_inhibitors"] and self.inhibited():
            # something (a film, a call) asked the screen to stay as it is;
            # look again later for as long as the user stays away
            if not self.retry_id:
                self.retry_id = GLib.timeout_add_seconds(RETRY_SECONDS, self._retry)
            return
        cmd = [sys.executable, "-m", "radar_saver", "--saver"]
        if self.config_path:
            cmd += ["--config", self.config_path]
        env = dict(os.environ)
        pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = pkg_parent + os.pathsep + env.get("PYTHONPATH", "")
        try:
            self.child = subprocess.Popen(cmd, env=env, cwd=pkg_parent)
            print("radar-saver: user idle, saver started", flush=True)
        except OSError as exc:
            print(f"radar-saver: could not start the saver: {exc}", flush=True)

    def _retry(self):
        self.retry_id = 0
        if self.idle_time_ms() >= self.idle_ms:
            self.try_start()
        return GLib.SOURCE_REMOVE

    def stop(self, *_args):
        if self.running():
            self.child.terminate()
        self.loop.quit()
        return GLib.SOURCE_REMOVE

    def run(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self.stop)
        print(f"radar-saver: watching for {self.idle_ms / 60000:g} min of idle", flush=True)
        self.loop.run()
        return 0


def run_daemon(cfg, config_path=None):
    try:
        daemon = Daemon(cfg, config_path)
    except GLib.Error as exc:
        print("radar-saver: this desktop does not offer GNOME's idle monitor "
              f"({exc.message}).\nUse your desktop's own idle hook to run "
              "'radar-saver --saver' instead (e.g. swayidle).", file=sys.stderr)
        return 1
    return daemon.run()
