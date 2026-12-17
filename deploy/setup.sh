#!/usr/bin/env bash
# Install or update the bot on an Ubuntu/Debian server (Oracle Cloud Always Free works) as a systemd service.
#   curl -fsSL https://raw.githubusercontent.com/Sokotniuk/Electricity_bot/main/deploy/setup.sh | bash
# Running it again updates the code and restarts the bot. Your .env and bot.db are kept.
set -euo pipefail

APP="$HOME/Electricity_bot"
REPO="https://github.com/Sokotniuk/Electricity_bot.git"
SERVICE=electricity-bot

echo "==> System packages"
sudo apt-get update -qq
sudo apt-get install -y -qq git curl ca-certificates >/dev/null

echo "==> uv (Python manager)"
export PATH="$HOME/.local/bin:$PATH"
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh

echo "==> Code"
if [ -d "$APP/.git" ]; then git -C "$APP" pull --ff-only; else git clone -q "$REPO" "$APP"; fi
cd "$APP"

echo "==> Python 3.13 and dependencies"
[ -x .venv/bin/python ] || uv venv -q --python 3.13 .venv
VIRTUAL_ENV="$APP/.venv" uv pip install -q -r requirements.txt

if [ ! -f .env ]; then cp .env.example .env; fi
chmod 600 .env

echo "==> systemd service"
sudo tee /etc/systemd/system/$SERVICE.service >/dev/null <<UNIT
[Unit]
Description=Electricity bot (Telegram)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$APP
ExecStart=$APP/.venv/bin/python bot.py
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable -q $SERVICE

if grep -qE '^BOT_TOKEN=.+' .env; then
  sudo systemctl restart $SERVICE
  sleep 3
  systemctl --no-pager --lines=5 status $SERVICE || true
  echo
  echo "Done. Logs: journalctl -u $SERVICE -f"
else
  echo
  echo "Almost done. Put your BOT_TOKEN (and LLM_API_KEY) into the settings file:"
  echo "    nano $APP/.env"
  echo "then start the bot:"
  echo "    sudo systemctl start $SERVICE"
fi
