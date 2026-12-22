#!/usr/bin/env bash
# Install on a Linux VPS (Debian/Ubuntu). Safe to re-run.
#   sudo ./deploy/install.sh            # systemd timer (default)
#   sudo ./deploy/install.sh --cron     # cron instead
set -euo pipefail

APP_DIR=/opt/lead-scoring
APP_USER=leadscoring
SCHEDULER=systemd
[[ "${1:-}" == "--cron" ]] && SCHEDULER=cron

if [[ $EUID -ne 0 ]]; then
  echo "Run as root (sudo)." >&2
  exit 1
fi

PYTHON=$(command -v python3.12 || command -v python3.11 || true)
if [[ -z "$PYTHON" ]]; then
  echo "Python 3.11+ not found. Install it first (e.g. apt install python3.11 python3.11-venv)." >&2
  exit 1
fi

SRC_DIR=$(cd "$(dirname "$0")/.." && pwd)

id -u "$APP_USER" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$APP_DIR"
rsync -a --delete --exclude .venv --exclude state --exclude logs --exclude out \
  --exclude config/.env --exclude .git "$SRC_DIR"/ "$APP_DIR"/
mkdir -p "$APP_DIR"/{state,logs,out}

if [[ ! -f "$APP_DIR/config/.env" ]]; then
  cp "$APP_DIR/config/.env.example" "$APP_DIR/config/.env"
  echo "Created $APP_DIR/config/.env: fill in your keys before the first real run."
fi
chmod 600 "$APP_DIR/config/.env"

"$PYTHON" -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q "$APP_DIR"
if grep -qE '^ANTHROPIC_API_KEY=.+' "$APP_DIR/config/.env"; then
  "$APP_DIR/.venv/bin/pip" install -q "$APP_DIR[agent]"
fi
chown -R "$APP_USER:$APP_USER" "$APP_DIR"

if [[ "$SCHEDULER" == "systemd" ]]; then
  install -m 644 "$APP_DIR/deploy/systemd/lead-scoring.service" /etc/systemd/system/
  install -m 644 "$APP_DIR/deploy/systemd/lead-scoring.timer" /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable --now lead-scoring.timer
  echo "Installed. Next run: $(systemctl list-timers lead-scoring.timer --no-legend | awk '{print $1, $2, $3}')"
else
  crontab -u "$APP_USER" "$APP_DIR/deploy/crontab.example"
  echo "Installed crontab for $APP_USER."
fi

echo "Smoke test (mock mode, no keys):"
sudo -u "$APP_USER" "$APP_DIR/.venv/bin/lead-scoring" score --mode mock --agent deterministic \
  --state "$APP_DIR/state/smoke.db" --out "$APP_DIR/out/smoke" --log-level ERROR --fresh | tail -3
