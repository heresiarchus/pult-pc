"""Запуск пульта у вікні й показ QR-коду для телефону: двічі клацни цей файл.

Щоб зупинити, закрий вікно. Для роботи у фоні без вікна — install.py (автозапуск).
"""
import runpy
import sys
from pathlib import Path

SERVER = Path(__file__).resolve().parent / "server.py"

if __name__ == "__main__":
    sys.argv = [str(SERVER), "--qr", *sys.argv[1:]]
    try:
        runpy.run_path(str(SERVER), run_name="__main__")
    except SystemExit:
        pass
    try:
        input("\nНатисни Enter, щоб закрити вікно.")
    except (EOFError, KeyboardInterrupt):
        pass
