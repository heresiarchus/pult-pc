#!/usr/bin/env python3
"""Збирає dist/Пульт-ПК-Windows.zip: пульт разом з Python, нічого не треба встановлювати окремо.

    python build_windows.py                   остання версія Python 3.14 для x64
    python build_windows.py --python 3.14.11  конкретна версія
    python build_windows.py --arch arm64      для Windows на ARM

Python береться з офіційного пакета Python Software Foundation на nuget.org: там ті самі підписані
файли, що й у встановлювачі з python.org. Хеш пакета звіряється з каталогом nuget.org,
qrcode з PyPI — за sha256. Збирати можна на Windows, Linux чи macOS.

Що всередині архіву (папка «Пульт ПК»):
    Пульт ПК.exe            pythonw.exe від PSF, лише перейменований (підпис лишається дійсним)
    python3XX.dll …         решта Python, яка має лежати поруч з exe
    python3XX._pth          де Python шукає модулі; заодно ізолює його від інших Python на ПК
    runtime\\               стандартна бібліотека й модулі Python
    app\\                   сам пульт, sitecustomize.py (подвійне клацання → встановлення) і qrcode
    Як встановити.txt
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import shutil
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
NUGET = "https://api.nuget.org/v3-flatcontainer"
NUGET_REGISTRATION = "https://api.nuget.org/v3/registration5-semver1"
PACKAGES = {"x64": "python", "arm64": "pythonarm64"}
QRCODE_VERSION = "8.2"
EXE_NAME = "Пульт ПК.exe"
TOP = "Пульт ПК"

APP_FILES = ["server.py", "controls.py", "win.py", "winsetup.py", "apkpatch.py", "updater.py", "lamp.py", "tuya.py",
             "ledvance.py"]
WEB_FILES = ["index.html", "manifest.webmanifest", "icon.svg", "icon-192.png", "icon-512.png", "icon.ico",
             "pult.apk", "page-sig.json"]  # pult.apk і підпис сторінки page-sig.json — з build_android.py
ROOT_FILES = ["python3.dll", "vcruntime140.dll", "vcruntime140_1.dll"]  # + python3XX.dll
# Пульту не потрібні: менше файлів — швидше встановлення.
SKIP_LIB = {"site-packages", "ensurepip", "venv", "idlelib", "tkinter", "turtledemo", "turtle.py", "test",
            "lib2to3", "pydoc_data", "__phello__", "__hello__.py", "sqlite3", "curses", "dbm", "antigravity.py",
            "this.py"}
SKIP_DLLS = {"_sqlite3.pyd", "sqlite3.dll", "_remote_debugging.pyd", "_tkinter.pyd", "tcl86t.dll", "tk86t.dll",
             "winsound.pyd"}


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "pc-remote-build"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except OSError as e:
            if attempt == 3:
                raise SystemExit(f"Не вдалося завантажити {url}: {e}")
            time.sleep(2 ** attempt)
    raise AssertionError


def pick_version(package: str, wanted: str) -> str:
    versions = json.loads(fetch(f"{NUGET}/{package}/index.json"))["versions"]
    stable = [v for v in versions if re.fullmatch(r"\d+\.\d+\.\d+", v)]
    if re.fullmatch(r"\d+\.\d+\.\d+", wanted):
        if wanted not in stable:
            raise SystemExit(f"На nuget.org немає {package} {wanted}")
        return wanted
    series = [v for v in stable if v.startswith(wanted + ".")]
    if not series:
        raise SystemExit(f"На nuget.org немає {package} {wanted}.x")
    return max(series, key=lambda v: tuple(map(int, v.split("."))))


def download_python(package: str, version: str, cache: Path) -> Path:
    path = cache / f"{package}.{version}.nupkg"
    leaf = json.loads(fetch(f"{NUGET_REGISTRATION}/{package}/{version}.json"))
    catalog = json.loads(fetch(leaf["catalogEntry"]))
    if catalog.get("packageHashAlgorithm", "").upper() != "SHA512":
        raise SystemExit("Невідомий алгоритм хешу пакета на nuget.org")
    if "Python Software Foundation" not in catalog.get("authors", ""):
        raise SystemExit(f"Пакет {package} опублікував не Python Software Foundation?")
    expected = catalog["packageHash"]
    if not path.exists():
        print(f"Завантажую Python {version} ({package}) з nuget.org…")
        path.write_bytes(fetch(f"{NUGET}/{package}/{version}/{package}.{version}.nupkg"))
    actual = base64.b64encode(hashlib.sha512(path.read_bytes()).digest()).decode()
    if actual != expected:
        path.unlink()
        raise SystemExit("Хеш пакета Python не збігається з nuget.org — спробуй ще раз.")
    return path


def download_qrcode(version: str, cache: Path) -> Path:
    path = cache / f"qrcode-{version}-py3-none-any.whl"
    meta = json.loads(fetch(f"https://pypi.org/pypi/qrcode/{version}/json"))
    wheel = next(u for u in meta["urls"] if u["filename"].endswith("-py3-none-any.whl"))
    if not path.exists():
        print(f"Завантажую qrcode {version} з PyPI…")
        path.write_bytes(fetch(wheel["url"]))
    if hashlib.sha256(path.read_bytes()).hexdigest() != wheel["digests"]["sha256"]:
        path.unlink()
        raise SystemExit("Хеш qrcode не збігається з PyPI — спробуй ще раз.")
    return path


def build(stage: Path, nupkg: Path, wheel: Path) -> str:
    """Розкласти файли збірки в stage. Повертає версію Python (наприклад, 314)."""
    with zipfile.ZipFile(nupkg) as z:
        names = [n for n in z.namelist() if n.startswith("tools/")]
        dll = next(n for n in names if re.fullmatch(r"tools/python3\d+\.dll", n))
        ver = re.search(r"python(3\d+)\.dll", dll).group(1)

        def put(src: str, dst: Path) -> None:
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(z.read(src))

        put("tools/pythonw.exe", stage / EXE_NAME)
        for name in [f"python{ver}.dll", *ROOT_FILES]:
            put(f"tools/{name}", stage / name)
        put("tools/LICENSE.txt", stage / "runtime" / "LICENSE-Python.txt")
        for n in names:
            if n.endswith("/") or "__pycache__" in n:
                continue
            rel = n[len("tools/"):]
            top, _, rest = rel.partition("/")
            if top == "DLLs" and rest and rest not in SKIP_DLLS:
                put(n, stage / "runtime" / "DLLs" / rest)
            elif top == "Lib" and rest and rest.split("/")[0] not in SKIP_LIB:
                put(n, stage / "runtime" / "Lib" / rest)

    (stage / f"python{ver}._pth").write_text(
        # лише ASCII: Python читає цей файл ще до того, як знає про кодування
        "# Module search paths. Other Pythons and PYTHON* variables on this PC are ignored.\r\n"
        "runtime\\Lib\r\nruntime\\DLLs\r\napp\r\napp\\vendor\r\nimport site\r\n", "ascii")

    app = stage / "app"
    app.mkdir(parents=True)
    for name in APP_FILES:
        shutil.copyfile(HERE / name, app / name)
    shutil.copyfile(HERE / "windows" / "sitecustomize.py", app / "sitecustomize.py")
    (app / "web").mkdir()
    for name in WEB_FILES:
        if (HERE / "web" / name).exists():
            shutil.copyfile(HERE / "web" / name, app / "web" / name)
        else:
            print(f"Увага: немає web/{name}" + (" — спершу запусти build_android.py" if name.endswith(".apk") else ""))
    with zipfile.ZipFile(wheel) as z:
        for n in z.namelist():
            if n.startswith("qrcode/") and not n.endswith("/") and "/tests/" not in n:
                dst = app / "vendor" / n
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(z.read(n))
            elif re.search(r"\.dist-info/LICENSE", n):
                (app / "vendor" / "LICENSE-qrcode.txt").write_bytes(z.read(n))
    shutil.copyfile(HERE / "windows" / "Як встановити.txt", stage / "Як встановити.txt")
    return ver


def make_zip(stage: Path, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    stamp = time.localtime()[:6]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in sorted(stage.rglob("*")):
            if f.is_file():
                info = zipfile.ZipInfo(f"{TOP}/{f.relative_to(stage).as_posix()}", stamp)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                z.writestr(info, f.read_bytes(), compresslevel=9)


def main() -> int:
    ap = argparse.ArgumentParser(description="Збірка Пульта ПК для Windows")
    ap.add_argument("--python", default="3.14", help="версія Python: серія (3.14) або точна (3.14.11)")
    ap.add_argument("--arch", choices=sorted(PACKAGES), default="x64")
    ap.add_argument("--out", default=str(HERE / "dist"), help="куди покласти архів")
    args = ap.parse_args()

    cache = HERE / "build" / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    package = PACKAGES[args.arch]
    version = pick_version(package, args.python)
    nupkg = download_python(package, version, cache)
    wheel = download_qrcode(QRCODE_VERSION, cache)

    stage = HERE / "build" / "stage"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    build(stage, nupkg, wheel)

    suffix = "" if args.arch == "x64" else f"-{args.arch}"
    out = Path(args.out) / f"Пульт-ПК-Windows{suffix}.zip"
    make_zip(stage, out)
    files = sum(1 for f in stage.rglob("*") if f.is_file())
    print(f"Готово: {out} ({out.stat().st_size / 1e6:.1f} МБ, {files} файлів, Python {version} {args.arch})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
