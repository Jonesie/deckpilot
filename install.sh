#!/usr/bin/env bash
# Installs DeckPilot for the current user.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
APP="$HOME/.local/share/deckpilot"
BIN="$HOME/.local/bin"

echo "==> System packages (needs sudo)"
if command -v apt-get >/dev/null; then
  sudo apt-get install -y python3-venv python3-tk libhidapi-libusb0 fonts-dejavu-core
elif command -v dnf >/dev/null; then
  sudo dnf install -y python3-tkinter hidapi dejavu-sans-fonts
elif command -v pacman >/dev/null; then
  sudo pacman -S --needed --noconfirm python tk hidapi ttf-dejavu
else
  echo "Unknown distro: install python3 venv, tkinter and hidapi yourself."
fi

echo "==> udev rule so you can use the deck without root"
sudo cp "$HERE/70-streamdeck.rules" /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger

echo "==> Python environment"
mkdir -p "$APP" "$BIN"
python3 -m venv --system-site-packages "$APP/venv"
"$APP/venv/bin/pip" install -q --upgrade streamdeck pillow
cp "$HERE/deckpilot.py" "$HERE/deckpilot.svg" "$HERE/deckpilot.png" "$APP/"
cat > "$BIN/deckpilot" <<EOF
#!/bin/sh
exec "$APP/venv/bin/python" "$APP/deckpilot.py" "\$@"
EOF
chmod +x "$BIN/deckpilot"

echo "==> Background service (starts at login)"
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/deckpilot.service" <<EOF
[Unit]
Description=DeckPilot Stream Deck service
After=graphical-session.target
PartOf=graphical-session.target

[Service]
ExecStart=$BIN/deckpilot run
Restart=always
RestartSec=3

[Install]
WantedBy=graphical-session.target
EOF
systemctl --user daemon-reload
systemctl --user import-environment DISPLAY WAYLAND_DISPLAY XAUTHORITY DBUS_SESSION_BUS_ADDRESS 2>/dev/null || true
systemctl --user enable --now deckpilot.service

echo "==> Menu entry"
mkdir -p "$HOME/.local/share/applications"
# Named after the window's class, capital included, or the COSMIC dock can't match them up.
rm -f "$HOME/.local/share/applications/deckpilot.desktop"  # its name in earlier versions
cat > "$HOME/.local/share/applications/Deckpilot.desktop" <<EOF
[Desktop Entry]
Name=DeckPilot
Comment=Assign scripts and apps to Stream Deck buttons
Exec=$BIN/deckpilot config
Icon=$APP/deckpilot.svg
StartupWMClass=Deckpilot
Terminal=false
Type=Application
Categories=Utility;Settings;
EOF

echo
echo "Done. Unplug and replug the Stream Deck once, then open 'DeckPilot' from your app menu."
echo "Service log:  journalctl --user -u deckpilot -f"
