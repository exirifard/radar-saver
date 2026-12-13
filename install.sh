#!/bin/sh
# Install Radar Saver for the current user:
#   - a "radar-saver" command in ~/.local/bin
#   - a default config in ~/.config/radar-saver/config.toml (kept if it exists)
#   - an app-menu entry to start it by hand
#   - a systemd user service that starts the saver when you have been idle
# Nothing is installed system-wide. Undo with ./uninstall.sh
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
PY=${PYTHON:-/usr/bin/python3}
CONFIG_HOME=${XDG_CONFIG_HOME:-$HOME/.config}
DATA_HOME=${XDG_DATA_HOME:-$HOME/.local/share}
BIN=$HOME/.local/bin

if ! "$PY" - <<'EOF'
import gi
gi.require_version("Gtk", "4.0")
gi.require_foreign("cairo")
import cairo, numpy, PIL, requests  # noqa: F401
EOF
then
    echo "Missing Python libraries. On Ubuntu/Debian:" >&2
    echo "  sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 python3-numpy python3-pil python3-requests" >&2
    exit 1
fi

mkdir -p "$BIN" "$CONFIG_HOME/radar-saver" "$CONFIG_HOME/systemd/user" "$DATA_HOME/applications"

cat > "$BIN/radar-saver" <<EOF
#!/bin/sh
# Launcher written by $HERE/install.sh
PYTHONPATH="$HERE\${PYTHONPATH:+:\$PYTHONPATH}" exec "$PY" -m radar_saver "\$@"
EOF
chmod +x "$BIN/radar-saver"

if [ ! -e "$CONFIG_HOME/radar-saver/config.toml" ]; then
    cp "$HERE/config.example.toml" "$CONFIG_HOME/radar-saver/config.toml"
    echo "Wrote $CONFIG_HOME/radar-saver/config.toml"
fi

cat > "$DATA_HOME/applications/radar-saver.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Radar Saver
Comment=Live Weather Canada radar as a WWII-style scope
Exec=$BIN/radar-saver --saver
Icon=weather-showers-scattered
Terminal=false
Categories=Utility;
EOF

cat > "$CONFIG_HOME/systemd/user/radar-saver.service" <<EOF
[Unit]
Description=Radar Saver: start the weather radar screensaver when idle
PartOf=graphical-session.target
After=graphical-session.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
ExecStart=$BIN/radar-saver --daemon
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=15

[Install]
WantedBy=graphical-session.target
EOF

systemctl --user daemon-reload
systemctl --user enable radar-saver.service
systemctl --user restart radar-saver.service

echo
echo "Installed. The saver starts after the idle time set in"
echo "  $CONFIG_HOME/radar-saver/config.toml"
echo "Try it now:   radar-saver --saver     (any key or mouse movement exits)"
echo "Preview:      radar-saver             (Esc quits, F toggles fullscreen)"
echo "Status:       systemctl --user status radar-saver"
