#!/usr/bin/env bash
# Запуск пульта у вікні терміналу й показ QR-коду для телефону.
cd "$(dirname "$(readlink -f "$0")")"
exec python3 server.py --qr "$@"
