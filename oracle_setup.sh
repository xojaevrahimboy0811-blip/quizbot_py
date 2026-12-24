#!/usr/bin/env bash
# Testchi: one-time setup on an Ubuntu server (Oracle Cloud Always Free VM).
# Run on the server:  bash oracle_setup.sh
set -euo pipefail

REPO="https://github.com/xojaevrahimboy0811-blip/quizbot_py.git"
APP_DIR="$HOME/quizbot_py"
ENV_FILE="$HOME/testchi.env"

echo "== 1/5 Paketlar o'rnatilmoqda =="
sudo apt-get update -y
sudo apt-get install -y git python3 python3-venv python3-pip

echo "== 2/5 Kod yuklanmoqda =="
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" pull --ff-only
else
  git clone "$REPO" "$APP_DIR"
fi

echo "== 3/5 Python kutubxonalari o'rnatilmoqda =="
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "== 4/5 Sozlamalar fayli =="
if [ ! -f "$ENV_FILE" ]; then
  cat > "$ENV_FILE" <<'EOF'
# Har bir qatorga Render -> Environment dagi qiymatni qo'ying.
TELEGRAM_TOKEN=
DATABASE_URL=
OWNER_TELEGRAM_ID=
GEMINI_API_KEY=
GROQ_API_KEY=
EOF
  chmod 600 "$ENV_FILE"
  echo ">>> $ENV_FILE yaratildi. Uni to'ldiring:  nano $ENV_FILE"
  echo ">>> To'ldirgach, shu skriptni yana bir marta ishga tushiring."
  exit 0
fi
if grep -qE '^TELEGRAM_TOKEN=$|^DATABASE_URL=$' "$ENV_FILE"; then
  echo ">>> $ENV_FILE da TELEGRAM_TOKEN yoki DATABASE_URL bo'sh. Avval to'ldiring:  nano $ENV_FILE"
  exit 1
fi

echo "== 5/5 Bot xizmat sifatida ishga tushirilmoqda =="
sudo tee /etc/systemd/system/testchi.service >/dev/null <<EOF
[Unit]
Description=Testchi Telegram bot (polling)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$APP_DIR/.venv/bin/python polling.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now testchi
sleep 5
sudo systemctl --no-pager status testchi | head -15
echo
echo "Tayyor. Loglar:      journalctl -u testchi -f"
echo "Yangilash:           cd $APP_DIR && git pull && sudo systemctl restart testchi"
