#!/bin/bash
set -euo pipefail

echo "=== Hot Wheels Blinkit Radar - EC2 Service Setup ==="

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ "$(id -u)" -eq 0 ] && [ -z "${SUDO_USER:-}" ] && id -u ubuntu >/dev/null 2>&1; then
    SERVICE_USER="ubuntu"
else
    SERVICE_USER="${SUDO_USER:-$USER}"
fi

if [ ! -x "$DIR/.venv/bin/python" ]; then
    echo "ERROR: Python virtualenv not found at $DIR/.venv/bin/python" >&2
    exit 1
fi

mkdir -p "$DIR/data"
chown "$SERVICE_USER:$SERVICE_USER" "$DIR/data"

ENV_FILE_PATH="$DIR/.env.blinkit"
if [ ! -f "$ENV_FILE_PATH" ]; then
    cp "$DIR/.env.blinkit.example" "$ENV_FILE_PATH"
    chown "$SERVICE_USER:$SERVICE_USER" "$ENV_FILE_PATH"
    chmod 600 "$ENV_FILE_PATH"
    echo "Created $ENV_FILE_PATH from .env.blinkit.example."
fi

cat <<EOF > /etc/systemd/system/hotwheels-blinkit.service
[Unit]
Description=Hot Wheels Blinkit Radar Bot
After=network.target

[Service]
Type=simple
User=$SERVICE_USER
WorkingDirectory=$DIR
Environment=PYTHONUNBUFFERED=1
Environment=ENV_FILE=.env.blinkit
ExecStart=$DIR/.venv/bin/python main.py
Restart=always
RestartSec=5
TimeoutStopSec=15
StandardOutput=append:$DIR/data/blinkit_service.log
StandardError=append:$DIR/data/blinkit_service.log

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable hotwheels-blinkit

if grep -Eq '^TELEGRAM_BOT_TOKEN=.+' "$ENV_FILE_PATH"; then
    systemctl restart hotwheels-blinkit
    echo "✅ hotwheels-blinkit.service is enabled and running."
    echo "Status: sudo systemctl status hotwheels-blinkit"
    echo "Logs:   tail -f $DIR/data/blinkit_service.log"
else
    echo "⚠️  hotwheels-blinkit.service installed & enabled, but NOT started yet."
    echo "Fill TELEGRAM_BOT_TOKEN and ADMIN_USER_ID in $ENV_FILE_PATH, then run:"
    echo "  sudo systemctl restart hotwheels-blinkit"
fi

if grep -Eq '^GITHUB_DISPATCH_TOKEN=.+' "$ENV_FILE_PATH"; then
    cat <<EOF > /etc/systemd/system/hotwheels-blinkit-dispatch.service
[Unit]
Description=Trigger GitHub Actions Blinkit Cloud Radar
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$SERVICE_USER
WorkingDirectory=$DIR
EnvironmentFile=$ENV_FILE_PATH
ExecStart=/usr/bin/python3 -c 'import json, os, urllib.request; repo=os.getenv("GITHUB_DISPATCH_REPO","void4alt/blinkit-cloud-scraper"); req=urllib.request.Request(f"https://api.github.com/repos/{repo}/actions/workflows/blinkit_sync.yml/dispatches", data=json.dumps({"ref": "main"}).encode(), headers={"Authorization": "Bearer " + os.environ["GITHUB_DISPATCH_TOKEN"], "Accept": "application/vnd.github+json"}, method="POST"); urllib.request.urlopen(req, timeout=15)'
EOF

    cat <<EOF > /etc/systemd/system/hotwheels-blinkit-dispatch.timer
[Unit]
Description=Run Blinkit Cloud Radar every 5 minutes

[Timer]
OnCalendar=*:0/5
AccuracySec=5s
Persistent=false

[Install]
WantedBy=timers.target
EOF

    systemctl daemon-reload
    systemctl enable --now hotwheels-blinkit-dispatch.timer
    echo "✅ hotwheels-blinkit-dispatch.timer enabled (every 5 minutes)."
fi
