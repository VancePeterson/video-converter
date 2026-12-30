#!/usr/bin/env bash
# Provision the converter on a Debian or Ubuntu LXC.
# Run as root from the repository root:  sudo ./deploy/install.sh
set -euo pipefail

APP_DIR=/opt/video-converter
DATA_DIR=/var/lib/mediaconvert
SERVICE_USER=mediaconvert
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Run this with sudo." >&2
  exit 1
fi

echo "==> Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends \
  ffmpeg python3 python3-venv python3-pip ca-certificates rsync curl

echo "==> Creating the $SERVICE_USER service account"
if ! id "$SERVICE_USER" &>/dev/null; then
  useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi

echo "==> Installing the application into $APP_DIR"
mkdir -p "$APP_DIR"
# Copy the app itself, never the local venv or scratch data.
rsync -a --delete \
  --exclude '.venv' --exclude '.git' --exclude '__pycache__' \
  --exclude '*.pyc' --exclude 'deploy' \
  "$REPO_DIR/app" "$REPO_DIR/requirements.txt" "$APP_DIR/"

echo "==> Building the virtualenv"
if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
  python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

echo "==> Preparing $DATA_DIR"
mkdir -p "$DATA_DIR/uploads" "$DATA_DIR/outputs"
chown -R "$SERVICE_USER:$SERVICE_USER" "$DATA_DIR"
chmod 750 "$DATA_DIR"
chown -R root:root "$APP_DIR"

echo "==> Installing systemd units"
install -m 644 "$REPO_DIR/deploy/video-converter.service" /etc/systemd/system/
install -m 644 "$REPO_DIR/deploy/update-ytdlp.service"    /etc/systemd/system/
install -m 644 "$REPO_DIR/deploy/update-ytdlp.timer"      /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now video-converter.service
systemctl enable --now update-ytdlp.timer

sleep 2
echo
if curl -fsS --max-time 5 http://127.0.0.1:8099/healthz >/dev/null; then
  echo "==> Service is up:"
  curl -fsS http://127.0.0.1:8099/healthz; echo
else
  echo "!! Service did not answer on 127.0.0.1:8099. Check:" >&2
  echo "   journalctl -u video-converter -n 50 --no-pager" >&2
  exit 1
fi

cat <<'NOTE'

Installed. Next steps:

  1. Point a Cloudflare tunnel at http://127.0.0.1:8099
     See deploy/cloudflared-config.example.yml.

  2. Put Cloudflare Access in front of the hostname, or set
     MC_PASSWORD= in /etc/systemd/system/video-converter.service.
     With neither, anyone who finds the URL can use your CPU.

  3. Useful commands:
       systemctl status video-converter
       journalctl -u video-converter -f
       systemctl start update-ytdlp.service    # update yt-dlp now
NOTE
