"""Встановлення пульта на Windows: двічі клацни цей файл.

Це звичайний .py, а не .bat: його виконує підписаний Python, тому
«Інтелектуальне керування програмами» (Smart App Control) його не блокує.
"""
import json
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
SERVER = HERE / "server.py"


def main() -> None:
    print("Пульт ПК: встановлення\n")
    if sys.platform != "win32":
        print("Цей файл для Windows. На Linux запусти: bash install-linux.sh")
        return
    if sys.version_info < (3, 9):
        print("Потрібен Python 3.9 або новіший: https://www.python.org/downloads/")
        return

    print("1/2  Ставлю пакет для QR-коду…")
    pip = subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", "--disable-pip-version-check",
                          "-q", "-r", str(HERE / "requirements.txt")])
    print("     Готово." if pip.returncode == 0 else
          "     Не вийшло (немає інтернету?). Пульт працюватиме й так, лише замість QR-коду буде посилання.")

    answer = input("\n2/2  Запускати пульт автоматично разом з Windows? [Т/н] ").strip().lower()
    if answer in ("н", "n", "ні", "no"):
        print("\nДобре. Щоб запустити пульт, двічі клацни start.py.")
        return
    subprocess.run([sys.executable, str(SERVER), "--autostart", "on"], check=True)

    port = json.loads((HERE / "config.json").read_text("utf-8")).get("port", 8765)
    print("\nВідкриваю сторінку з QR-кодом для телефону…")
    time.sleep(2)
    webbrowser.open(f"http://127.0.0.1:{port}/connect")
    print(f"Якщо не відкрилась — набери в браузері: http://127.0.0.1:{port}/connect")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print(f"\nПомилка: {e}")
    try:
        input("\nНатисни Enter, щоб закрити вікно.")
    except (EOFError, KeyboardInterrupt):
        pass
