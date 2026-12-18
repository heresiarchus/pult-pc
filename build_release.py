#!/usr/bin/env python3
"""Готує файли нової версії для GitHub Releases (запускає .github/workflows/release.yml).

    python build_android.py && python build_windows.py && python build_release.py

У dist/release/ з'являються:
    PultPC-Windows.zip  — збірка для Windows (з неї й ставлять пульт уперше, і оновлюються)
    PultPC-Linux.zip    — пульт для Linux (оновлення; уперше ставлять за README)
    PultPC.apk          — застосунок для Android (оновлення телефон бере в ПК, тут — для зручності)
    latest.json         — що за версія й контрольні суми файлів: за ним пульти шукають оновлення
    notes.md            — опис версії для сторінки релізу (з CHANGELOG.md)
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import time
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "dist" / "release"
WINDOWS_ZIP = HERE / "dist" / "Пульт-ПК-Windows.zip"
APK = HERE / "web" / "pult.apk"

# що потрапляє в архів для Linux (папка pc-remote/)
LINUX_FILES = [
    "server.py", "controls.py", "linux.py", "updater.py", "apkpatch.py", "win.py", "winsetup.py",
    "lamp.py", "tuya.py", "ledvance.py",
    "install.py", "start.py", "autostart_off.py", "start.sh", "install-linux.sh", "requirements.txt",
    "README.md", "CHANGELOG.md",
    "web/index.html", "web/manifest.webmanifest", "web/icon.svg", "web/icon-192.png", "web/icon-512.png",
    "web/icon.ico", "web/pult.apk", "web/page-sig.json",
]

sys.path.insert(0, str(HERE))
from controls import APP_NEEDED, UPDATE_REPO, VERSION, version_code  # noqa: E402


def notes(version: str) -> str:
    """Розділ «## версія» з CHANGELOG.md."""
    text = (HERE / "CHANGELOG.md").read_text("utf-8")
    m = re.search(rf"^## {re.escape(version)}\b[^\n]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not m or not m.group(1).strip():
        raise SystemExit(f"У CHANGELOG.md немає розділу «## {version}» — опиши, що нового.")
    return m.group(1).strip()


def linux_zip(out: Path) -> None:
    stamp = time.localtime()[:6]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for name in LINUX_FILES:
            src = HERE / name
            if not src.is_file():
                raise SystemExit(f"Немає {name}" + (" — спершу запусти build_android.py" if name.endswith(".apk") else ""))
            info = zipfile.ZipInfo(f"pc-remote/{name}", stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o755 if name.endswith(".sh") else 0o644) << 16
            z.writestr(info, src.read_bytes(), compresslevel=9)


def check_page_sig() -> None:
    """Підпис сторінки (build_android.py) має бути саме для цієї версії й саме цього web/index.html:
    інакше застосунок не прийме сторінку з ПК і проситиме перевстановлення."""
    try:
        sig = json.loads((HERE / "web" / "page-sig.json").read_text("utf-8"))
    except (OSError, ValueError):
        raise SystemExit("Немає web/page-sig.json — спершу запусти build_android.py") from None
    html = hashlib.sha256((HERE / "web" / "index.html").read_bytes()).hexdigest()
    if sig.get("code") != version_code(VERSION) or sig.get("sha256") != html:
        raise SystemExit("web/page-sig.json не для цієї версії чи сторінки — запусти build_android.py ще раз")


def describe(path: Path) -> dict:
    data = path.read_bytes()
    return {"name": path.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def main() -> int:
    tag = sys.argv[1] if len(sys.argv) > 1 else ""
    if tag and tag != f"v{VERSION}":
        raise SystemExit(f"Тег {tag} не збігається з версією в controls.py ({VERSION}): тег має бути v{VERSION}.")
    text = notes(VERSION)
    if not WINDOWS_ZIP.is_file():
        raise SystemExit("Немає збірки для Windows — спершу запусти build_windows.py")
    if not APK.is_file():
        raise SystemExit("Немає web/pult.apk — спершу запусти build_android.py")
    check_page_sig()

    shutil.rmtree(OUT, ignore_errors=True)
    OUT.mkdir(parents=True)
    shutil.copyfile(WINDOWS_ZIP, OUT / "PultPC-Windows.zip")
    linux_zip(OUT / "PultPC-Linux.zip")
    shutil.copyfile(APK, OUT / "PultPC.apk")

    apk = describe(OUT / "PultPC.apk")
    apk["code"] = version_code(VERSION)
    apk["needed"] = version_code(APP_NEEDED)  # чи доведеться після ПК оновлювати й застосунок
    manifest = {
        "version": VERSION,
        "date": time.strftime("%Y-%m-%d"),
        "notes": text,
        "files": {
            "windows": describe(OUT / "PultPC-Windows.zip"),
            "linux": describe(OUT / "PultPC-Linux.zip"),
            "apk": apk,
        },
    }
    (OUT / "latest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8")
    readme = f"https://github.com/{UPDATE_REPO}#"
    (OUT / "notes.md").write_text(
        f"{text}\n\n---\n**Як встановити вперше.**\n"
        "- Windows: завантаж `PultPC-Windows.zip`, розпакуй і двічі клацни «Пульт ПК».\n"
        "- Linux: завантаж `PultPC-Linux.zip` і розпакуй у домашню теку (вийде `~/pc-remote`). У цій теці відкрий "
        "термінал, запусти `./install-linux.sh`, а потім `./start.sh`: відкриється сторінка з QR-кодом. "
        f"[Докладніше]({readme}linux-debianubuntu-gnome)\n"
        "- Android: застосунок пропонує сам пульт у браузері телефона.\n\n"
        "**Як оновити.** Нічого завантажувати не треба: пульт сам знайде цю версію. Натисни «Оновити» на телефоні "
        "(стрілка вгорі → «Перевірити оновлення») або на ПК: Windows — Пуск → «Пульт ПК»; "
        "Linux — `./start.sh` чи <http://127.0.0.1:8765/connect>.\n\n"
        "Linux вручну (пульт з git — `git pull`): розпакуй `PultPC-Linux.zip` туди ж, де лежить `pc-remote`, "
        "і заміни файли (ключ і налаштування в `config.json` лишаться), а тоді перезапусти пульт: "
        f"`systemctl --user restart pc-remote` або знову `./start.sh`. [Докладніше]({readme}оновлення)\n", "utf-8")
    for f in sorted(OUT.iterdir()):
        print(f"{f.name:22} {f.stat().st_size / 1e6:6.2f} МБ")
    print(f"Готово: версія {VERSION} у {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
