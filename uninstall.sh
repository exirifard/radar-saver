#!/bin/sh
# Remove what install.sh set up. Your config file is left in place.
set -u

CONFIG_HOME=${XDG_CONFIG_HOME:-$HOME/.config}
DATA_HOME=${XDG_DATA_HOME:-$HOME/.local/share}

systemctl --user disable --now radar-saver.service 2>/dev/null
rm -f "$CONFIG_HOME/systemd/user/radar-saver.service"
systemctl --user daemon-reload
rm -f "$HOME/.local/bin/radar-saver" "$DATA_HOME/applications/radar-saver.desktop"
rm -rf "${XDG_CACHE_HOME:-$HOME/.cache}/radar-saver"

echo "Radar Saver removed. Config kept at $CONFIG_HOME/radar-saver/config.toml"
