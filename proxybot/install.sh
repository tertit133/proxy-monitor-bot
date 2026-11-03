#!/usr/bin/env bash
set -euo pipefail

SERVICE=proxybot
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ $EUID -ne 0 ]]; then
    echo "Запустите от имени root:  sudo bash install.sh"
    exit 1
fi

echo "==> Устанавливаю Python..."
apt-get -o DPkg::Lock::Timeout=300 update -qq
DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y -qq python3 python3-venv python3-pip > /dev/null

if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    echo "Нужен Python 3.10 или новее, а на сервере $(python3 -V). Нужна Ubuntu 22.04/24.04 или Debian 12."
    exit 1
fi

sed -i 's/\r$//' "$APP_DIR/config.ini" "$APP_DIR/requirements.txt"

echo "==> Устанавливаю зависимости..."
python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install -q --disable-pip-version-check -r "$APP_DIR/requirements.txt"

echo "==> Проверяю прокси из config.ini (до 30 секунд)..."
if ! "$APP_DIR/venv/bin/python" "$APP_DIR/bot.py" --check; then
    echo
    echo "Исправьте ошибку в config.ini и запустите установку ещё раз:  bash install.sh"
    exit 1
fi

echo "==> Создаю службу $SERVICE..."
cat > "/etc/systemd/system/$SERVICE.service" <<EOF
[Unit]
Description=Telegram proxy monitoring bot
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$APP_DIR
ExecStart="$APP_DIR/venv/bin/python" "$APP_DIR/bot.py"
Restart=always
RestartSec=10
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --quiet "$SERVICE"
systemctl restart "$SERVICE"
sleep 5

echo
if systemctl is-active --quiet "$SERVICE"; then
    echo "ГОТОВО: бот установлен и запущен, он будет сам включаться после перезагрузки сервера."
    echo "  Логи:        journalctl -u $SERVICE -f"
    echo "  Перезапуск:  systemctl restart $SERVICE"
else
    echo "ОШИБКА: бот не запустился. Последние сообщения из лога:"
    journalctl -u "$SERVICE" -n 15 --no-pager
    exit 1
fi
