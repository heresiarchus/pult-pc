#!/usr/bin/env python3
"""Збирає застосунок для Android: web/pult.apk (сервер пульта роздає його телефонам).

    python build_android.py

Потрібні JDK 17+ і Android SDK з platforms;android-35 та build-tools 35+ (шлях — у ANDROID_HOME).
Gradle не потрібен: застосунок крихітний і без сторонніх бібліотек, тож збирається напряму aapt2, javac, d8.

Підпис — ключем android/pult.keystore. Пароль до нього: змінна оточення PULT_KEYSTORE_PASSWORD
(на GitHub — секрет із такою назвою) або файл android/keystore-password.txt (його в git немає).
Той самий ключ потрібен, щоб нова версія ставилась поверх старої; згубиш ключ чи пароль —
застосунок доведеться видалити й поставити заново.
Сторінка застосунку — це той самий web/index.html, що й у браузері. Тим самим ключем підписується і вона:
web/page-sig.json. З цим підписом застосунок бере нову сторінку у свого ПК без перевстановлення
(PageUpdate.java), а підробку від когось у мережі не прийме. Для підпису потрібен пакет cryptography.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "android"
OUT = HERE / "web" / "pult.apk"
BUILD = HERE / "build" / "android"
PLATFORM = "android-35"
MIN_SDK, TARGET_SDK = 24, 35
WEB_ASSETS = ["index.html", "icon.svg", "icon-192.png", "icon-512.png", "jsqr.js", "jsqr-LICENSE.txt"]
KEYSTORE, KEY_ALIAS = SRC / "pult.keystore", "pult"
PASSWORD_FILE = SRC / "keystore-password.txt"
PAGE_SIG = HERE / "web" / "page-sig.json"
PAGE_PREFIX = b"PultPC page\n"  # підписане: PAGE_PREFIX + versionCode + "\n" + web/index.html


def keystore_password() -> str:
    password = os.environ.get("PULT_KEYSTORE_PASSWORD", "").strip()
    if not password and PASSWORD_FILE.is_file():
        password = PASSWORD_FILE.read_text("utf-8").strip()
    if not password:
        raise SystemExit("Немає пароля до android/pult.keystore: задай PULT_KEYSTORE_PASSWORD "
                         "або поклади його в android/keystore-password.txt.")
    return password


def sdk() -> tuple[Path, Path]:
    roots = [os.environ.get(v) for v in ("ANDROID_HOME", "ANDROID_SDK_ROOT")]
    roots += [str(Path.home() / "Android" / "Sdk"), str(Path.home() / "android-sdk"),
              str(Path.home() / "AppData" / "Local" / "Android" / "Sdk")]
    for root in filter(None, roots):
        root = Path(root)
        jar = root / "platforms" / PLATFORM / "android.jar"
        tools = sorted((root / "build-tools").glob("3[5-9].*"), key=lambda p: [int(x) for x in re.findall(r"\d+", p.name)])
        if jar.exists() and tools:
            return jar, tools[-1]
    raise SystemExit(f"Не знайдено Android SDK з platforms;{PLATFORM} і build-tools 35+. Вкажи шлях у ANDROID_HOME.")


def run(*args) -> None:
    result = subprocess.run([str(a) for a in args], capture_output=True, text=True)
    noise = ("Picked up", "warning: [options]", "1 warning", "2 warnings", "3 warnings", "Note:")
    out = "\n".join(line for line in (result.stdout + result.stderr).splitlines() if not line.startswith(noise))
    if result.returncode:
        raise SystemExit(f"Помилка: {' '.join(map(str, args[:2]))}\n{out}")
    if out.strip():
        print(out)


def tool(tools: Path, name: str) -> Path:
    exe = tools / (name + (".bat" if os.name == "nt" and name in ("d8", "apksigner") else ".exe" if os.name == "nt" else ""))
    return exe if exe.exists() else tools / name


def version() -> str:
    text = (HERE / "controls.py").read_text("utf-8")
    return re.search(r'VERSION = "([^"]+)"', text).group(1)


def version_code(ver: str) -> int:
    sys.path.insert(0, str(HERE))
    from controls import version_code as code

    return code(ver)


def page_message(code: int, html: bytes) -> bytes:
    return PAGE_PREFIX + str(code).encode("ascii") + b"\n" + html


def sign_page(code: int, password: str) -> None:
    """web/page-sig.json: підпис web/index.html ключем застосунку (RSA, SHA-256, PKCS#1 v1.5 — підпис
    щоразу той самий для тих самих даних). Застосунок звіряє його з сертифікатом, яким підписано сам APK."""
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.serialization import pkcs12
    except ImportError:
        raise SystemExit("Щоб підписати сторінку пульта, потрібен пакет cryptography: pip install cryptography") from None
    key, cert, _ = pkcs12.load_key_and_certificates(KEYSTORE.read_bytes(), password.encode("utf-8"))
    html = (HERE / "web" / "index.html").read_bytes()
    message = page_message(code, html)
    sig = key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    cert.public_key().verify(sig, message, padding.PKCS1v15(), hashes.SHA256())  # самоперевірка
    PAGE_SIG.write_text(json.dumps({
        "code": code,
        "sha256": hashlib.sha256(html).hexdigest(),  # щоб build_release.py помітив, якщо сторінку змінено після
        "sig": base64.b64encode(sig).decode("ascii"),
    }, indent=1) + "\n", "utf-8")


def main() -> int:
    android_jar, tools = sdk()
    ver = version()
    code = version_code(ver)  # 2.2 → 20200
    os.environ["PULT_KEYSTORE_PASSWORD"] = keystore_password()  # apksigner візьме звідси, не з командного рядка
    sign_page(code, os.environ["PULT_KEYSTORE_PASSWORD"])
    shutil.rmtree(BUILD, ignore_errors=True)
    for d in ("assets/web", "gen", "classes", "dex"):
        (BUILD / d).mkdir(parents=True)
    for name in WEB_ASSETS:
        shutil.copyfile(HERE / "web" / name, BUILD / "assets" / "web" / name)
    if (SRC / "assets").is_dir():  # файл-підтвердження для Android Developer Console (див. README)
        shutil.copytree(SRC / "assets", BUILD / "assets", dirs_exist_ok=True)

    print(f"Збираю «Пульт ПК» {ver} для Android (build-tools {tools.name})…")
    run(tool(tools, "aapt2"), "compile", "--dir", SRC / "res", "-o", BUILD / "res.zip")
    run(tool(tools, "aapt2"), "link", "-I", android_jar, "--manifest", SRC / "AndroidManifest.xml",
        "--min-sdk-version", MIN_SDK, "--target-sdk-version", TARGET_SDK,
        "--version-code", code, "--version-name", ver, "-A", BUILD / "assets", "--custom-package", "ua.pultpc.app",
        "--java", BUILD / "gen", "-o", BUILD / "base.apk", BUILD / "res.zip")
    sources = [*SRC.rglob("*.java"), *(BUILD / "gen").rglob("*.java")]
    stubs = tools / "core-lambda-stubs.jar"  # LambdaMetafactory, якого немає в android.jar
    run("javac", "-encoding", "UTF-8", "-source", "8", "-target", "8", "-bootclasspath", android_jar,
        "-classpath", stubs, "-Xlint:-options", "-d", BUILD / "classes", *sources)
    run(tool(tools, "d8"), "--release", "--min-api", MIN_SDK, "--lib", android_jar, "--output", BUILD / "dex",
        *(BUILD / "classes").rglob("*.class"))
    shutil.copyfile(BUILD / "base.apk", BUILD / "unaligned.apk")
    with zipfile.ZipFile(BUILD / "unaligned.apk", "a", zipfile.ZIP_DEFLATED) as z:
        z.write(BUILD / "dex" / "classes.dex", "classes.dex")
    run(tool(tools, "zipalign"), "-f", "-p", "4", BUILD / "unaligned.apk", BUILD / "aligned.apk")
    run(tool(tools, "apksigner"), "sign", "--ks", KEYSTORE, "--ks-key-alias", KEY_ALIAS,
        "--ks-pass", "env:PULT_KEYSTORE_PASSWORD", "--key-pass", "env:PULT_KEYSTORE_PASSWORD",
        "--out", OUT, BUILD / "aligned.apk")
    run(tool(tools, "apksigner"), "verify", OUT)
    Path(str(OUT) + ".idsig").unlink(missing_ok=True)
    print(f"Готово: {OUT} ({OUT.stat().st_size / 1024:.0f} КБ), підпис сторінки — {PAGE_SIG.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
