#!/usr/bin/env bash
# Встановлення пульта на Debian / Ubuntu з GNOME. Попросить пароль sudo.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

echo "==> Пакети: python3, python3-qrcode (QR-код), ddcutil (яскравість моніторів)"
sudo apt-get update -qq
sudo apt-get install -y python3 python3-qrcode ddcutil

echo "==> Доступ до віртуальної клавіатури (кнопки YouTube) і до моніторів (DDC/CI)"
sudo tee /etc/udev/rules.d/70-pc-remote.rules >/dev/null <<'EOF'
# Пульт ПК: користувач, який сидить за ПК, керує віртуальною клавіатурою й яскравістю моніторів
KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"
SUBSYSTEM=="i2c-dev", KERNEL=="i2c-[0-9]*", ATTRS{class}=="0x030000", TAG+="uaccess"
SUBSYSTEM=="i2c-dev", KERNEL=="i2c-[0-9]*", ATTRS{class}=="0x038000", TAG+="uaccess"
EOF
printf 'uinput\ni2c-dev\n' | sudo tee /etc/modules-load.d/pc-remote.conf >/dev/null
sudo modprobe uinput || true
sudo modprobe i2c-dev || true
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=misc --sysname-match=uinput || true
sudo udevadm trigger --subsystem-match=i2c-dev || true

echo
read -r -p "Запускати пульт автоматично після входу в систему? [Т/н] " answer
case "${answer,,}" in
  н|n|ні|no) echo "Добре. Запускай вручну: ./start.sh" ;;
  *) python3 server.py --autostart on ;;
esac
echo
echo "Готово. QR-код для телефону: ./start.sh або http://127.0.0.1:8765/connect"
echo "Якщо кнопки «на весь екран», «субтитри» чи «швидкість» не працюють — вийди з системи й зайди знову."
