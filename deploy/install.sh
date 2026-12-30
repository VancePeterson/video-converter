#!/usr/bin/env bash
# Provision the converter on a Debian or Ubuntu LXC.
# Run as root from the repository root:  sudo ./deploy/install.sh
set -euo pipefail

APP_DIR=/opt/video-converter
DATA_DIR=/var/lib/mediaconvert
CONF_DIR=/etc/video-converter
CONF_FILE="$CONF_DIR/env"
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

echo "==> Installing configuration"
mkdir -p "$CONF_DIR"
if [[ -f "$CONF_FILE" ]]; then
  echo "    $CONF_FILE already exists, leaving it untouched"
else
  install -m 640 "$REPO_DIR/deploy/video-converter.env.example" "$CONF_FILE"
  echo "    created $CONF_FILE from the example"
fi
chown root:"$SERVICE_USER" "$CONF_FILE"
chmod 640 "$CONF_FILE"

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

# Read back what the service will actually use.
get_conf() { grep -E "^${1}=" "$CONF_FILE" 2>/dev/null | tail -1 | cut -d= -f2- || true; }
BIND_HOST="$(get_conf MC_BIND_HOST)"; BIND_HOST="${BIND_HOST:-127.0.0.1}"
BIND_PORT="$(get_conf MC_BIND_PORT)"; BIND_PORT="${BIND_PORT:-8099}"
CONF_PASS="$(get_conf MC_PASSWORD)"

echo
echo "==> Effective configuration ($CONF_FILE)"
echo "    listening on : $BIND_HOST:$BIND_PORT"
echo "    password gate: $([[ -n "$CONF_PASS" ]] && echo "set" || echo "NOT set")"

if [[ "$BIND_HOST" != "127.0.0.1" && "$BIND_HOST" != "localhost" && -z "$CONF_PASS" ]]; then
  cat >&2 <<'WARN'

  !! This service is listening beyond loopback with no password.
     Anyone who can reach this port can run ffmpeg jobs on this container.
     Set MC_PASSWORD in /etc/video-converter/env, put Cloudflare Access in
     front of the hostname, or firewall the port to the tunnel host only.

WARN
fi

cat <<'NOTE'

Installed. Next steps:

  All configuration lives in /etc/video-converter/env. Re-running this
  installer will not overwrite it. After editing:
       systemctl daemon-reload && systemctl restart video-converter

  1. If cloudflared runs in THIS container, leave MC_BIND_HOST=127.0.0.1
     and point its ingress at http://127.0.0.1:8099.

     If cloudflared runs in ANOTHER container, set in /etc/video-converter/env:
       MC_BIND_HOST=0.0.0.0
       MC_FORWARDED_ALLOW_IPS=<ip of the container running cloudflared>
     and point its ingress at http://<this container ip>:8099.
     See deploy/cloudflared-config.example.yml.

  2. Put Cloudflare Access in front of the hostname, or set MC_PASSWORD
     in /etc/video-converter/env. With neither, anyone who finds the URL
     can use your CPU.

  3. Useful commands:
       systemctl status video-converter
       journalctl -u video-converter -f
       ss -ltnp | grep 8099                    # confirm the bind address
       systemctl start update-ytdlp.service    # update yt-dlp now
NOTE
