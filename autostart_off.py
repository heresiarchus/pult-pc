"""Вимкнути автозапуск пульта й зупинити фоновий пульт: двічі клацни цей файл."""
import subprocess
import sys
from pathlib import Path

SERVER = Path(__file__).resolve().parent / "server.py"

if __name__ == "__main__":
    subprocess.run([sys.executable, str(SERVER), "--autostart", "off"])
    try:
        input("\nНатисни Enter, щоб закрити вікно.")
    except (EOFError, KeyboardInterrupt):
        pass
