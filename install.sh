#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Installs NotifyMotion for Frigate for this user:
#  - the alarm service (systemd user unit `notifymotion`, starts at boot with linger, restarts on failure)
#  - the desktop app (menu entry "NotifyMotion", command `notifymotion-app`) and the tray icon (starts at login)
# Needs python3 (3.11+), PipeWire (pactl, pw-play); the app needs GTK 4 + libadwaita, the tray GTK 3 + XApp
# (all part of Linux Mint). Re-run it to update; the config is kept.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
dest="$HOME/.local/share/notifymotion/app"
unit="$HOME/.config/systemd/user/notifymotion.service"
appid=com.doomlord.NotifyMotion

python3 -c 'import sys, tomllib; sys.exit(sys.version_info < (3, 11))' || { echo "python3 3.11+ needed"; exit 1; }
command -v pw-play >/dev/null && command -v pactl >/dev/null || { echo "pw-play and pactl (PipeWire) needed"; exit 1; }

mkdir -p "$dest" "$HOME/.local/bin" "$(dirname "$unit")"
rm -rf "$dest/notifymotion" "$dest/nmapp" "$dest/sounds" "$dest/assets"
cp -r "$here/notifymotion" "$here/nmapp" "$here/sounds" "$here/assets" "$here/LICENSE" "$dest/"
find "$dest" -name __pycache__ -prune -exec rm -rf {} +

launcher() {  # name, python module
  cat > "$HOME/.local/bin/$1" <<EOS
#!/bin/sh
cd "$dest" && exec /usr/bin/python3 -m $2 "\$@"
EOS
  chmod +x "$HOME/.local/bin/$1"
}
launcher notifymotion notifymotion
launcher notifymotion-app nmapp
launcher notifymotion-tray nmapp.tray

# service
cat > "$unit" <<EOS
[Unit]
Description=NotifyMotion for Frigate (alarm sounds)
After=pipewire.service pipewire-pulse.service wireplumber.service network-online.target
Wants=pipewire.service pipewire-pulse.service wireplumber.service

[Service]
WorkingDirectory=$dest
ExecStart=/usr/bin/python3 -m notifymotion
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
EOS
"$HOME/.local/bin/notifymotion" --speakers >/dev/null   # writes ~/.config/notifymotion/config.toml on first run
systemctl --user daemon-reload
systemctl --user enable notifymotion.service >/dev/null
systemctl --user restart notifymotion.service

# desktop app: icon, menu entry
icondir="$HOME/.local/share/icons/hicolor/256x256/apps"
mkdir -p "$icondir" "$HOME/.local/share/applications"
cp "$here/assets/icon.png" "$icondir/$appid.png"
mkdir -p "$HOME/.local/share/icons/hicolor/scalable/status"
cp "$here"/assets/icons/*.svg "$HOME/.local/share/icons/hicolor/scalable/status/"
rm -f "$HOME"/.local/share/icons/hicolor/scalable/status/notifymotion-{dvr,line}-symbolic.svg   # removed in 1.2
gtk-update-icon-cache -q -t "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
cat > "$HOME/.local/share/applications/$appid.desktop" <<EOS
[Desktop Entry]
Type=Application
Name=NotifyMotion
GenericName=Camera Alarm
Comment=Alarm sounds for a Frigate zone
Exec=$HOME/.local/bin/notifymotion-app
Icon=$appid
Terminal=false
Categories=Utility;Security;
Keywords=camera;cctv;alarm;frigate;motion;
StartupWMClass=$appid
StartupNotify=true
Actions=library;settings;

[Desktop Action library]
Name=Alarm Library
Exec=$HOME/.local/bin/notifymotion-app --library

[Desktop Action settings]
Name=Settings
Exec=$HOME/.local/bin/notifymotion-app --settings
EOS
update-desktop-database -q "$HOME/.local/share/applications" 2>/dev/null || true

# tray icon at login (first install only: turning it off in Settings is kept)
auto="$HOME/.config/autostart/notifymotion-tray.desktop"
if [ ! -e "$HOME/.local/share/notifymotion/.tray-set" ]; then
  mkdir -p "$(dirname "$auto")"
  printf '[Desktop Entry]\nType=Application\nName=NotifyMotion tray icon\nExec=%s\nIcon=%s\nX-GNOME-Autostart-enabled=true\n' \
    "$HOME/.local/bin/notifymotion-tray" "$appid" > "$auto"
  touch "$HOME/.local/share/notifymotion/.tray-set"
fi
pkill -f "python3 -m nmapp.tray" 2>/dev/null || true
if [ -e "$auto" ] && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
  setsid "$HOME/.local/bin/notifymotion-tray" >/dev/null 2>&1 < /dev/null &
fi

loginctl show-user "$USER" -p Linger | grep -q yes || echo "Run: loginctl enable-linger   (so the service runs with nobody logged in)"
echo "Installed. App: NotifyMotion in the menu. Config: ~/.config/notifymotion/config.toml   Logs: journalctl --user -u notifymotion -f"
