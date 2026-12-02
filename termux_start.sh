#!/data/data/com.termux/files/usr/bin/bash
# Первый запуск в Termux: ставит Python и библиотеки (один раз) и открывает лаунчер.
#   bash termux_start.sh
set -e
cd "$(dirname "$0")"
if ! command -v python >/dev/null 2>&1; then
  pkg update -y && pkg install -y python
fi
python - <<'PY' || pip install requests openpyxl telethon
import requests, openpyxl, telethon
PY
termux-wake-lock 2>/dev/null || true      # чтобы Android не усыплял бота при выключенном экране
exec python launcher.py "$@"
