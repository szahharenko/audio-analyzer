#!/usr/bin/env bash
# First-boot provisioning for a Raspberry Pi 4B kiosk.
# Run as root on a fresh Raspberry Pi OS Lite 64-bit install.
#
#   curl -fsSL https://your.host/install.sh | sudo bash
#
# Or copy the repo over and:  sudo bash install.sh

set -euo pipefail

REPO_DIR="${REPO_DIR:-$(cd "$(dirname "$0")" && pwd)}"
APP_DIR="/opt/kiosk-recorder"
CFG_DIR="/etc/kiosk-recorder"
SPOOL_DIR="/var/lib/kiosk-recorder/spool"

if [[ $EUID -ne 0 ]]; then
    echo "Please run as root." >&2
    exit 1
fi

echo "==> Installing OS packages"
apt-get update
apt-get install -y \
    python3 python3-venv python3-pip \
    ffmpeg libportaudio2 alsa-utils \
    ca-certificates curl

echo "==> Creating service user"
id -u kiosk &>/dev/null || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin kiosk
usermod -aG audio kiosk

echo "==> Laying out directories"
mkdir -p "$APP_DIR" "$CFG_DIR" "$SPOOL_DIR"
chown -R kiosk:kiosk "$APP_DIR" "$SPOOL_DIR"

echo "==> Copying application"
install -m 0644 -o kiosk -g kiosk "$REPO_DIR/recorder.py"     "$APP_DIR/recorder.py"
install -m 0644 -o kiosk -g kiosk "$REPO_DIR/requirements.txt" "$APP_DIR/requirements.txt"

echo "==> Python virtualenv + deps"
sudo -u kiosk python3 -m venv "$APP_DIR/venv"
sudo -u kiosk "$APP_DIR/venv/bin/pip" install --upgrade pip
sudo -u kiosk "$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "==> Config"
if [[ ! -f "$CFG_DIR/config.toml" ]]; then
    install -m 0640 -o root -g kiosk "$REPO_DIR/config.example.toml" "$CFG_DIR/config.toml"
    echo "    Wrote $CFG_DIR/config.toml — edit it before starting the service."
else
    echo "    $CFG_DIR/config.toml already exists, leaving it alone."
fi

echo "==> systemd unit"
install -m 0644 "$REPO_DIR/kiosk-recorder.service" /etc/systemd/system/kiosk-recorder.service
systemctl daemon-reload
systemctl enable kiosk-recorder.service

cat <<EOF

Done.

Next:
  1. Edit $CFG_DIR/config.toml — set api_token, server.url, audio.input_device.
     Find the USB mic with:   arecord -L
  2. Start the service:       sudo systemctl start kiosk-recorder
  3. Watch logs:              journalctl -u kiosk-recorder -f

The service is enabled and will start automatically on every boot.
EOF
