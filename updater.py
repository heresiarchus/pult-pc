"""Оновлення пульта. Нові версії виходять на GitHub (Releases). Пульт сам перевіряє, чи є новіша,
а кнопка «Оновити» на телефоні чи на ПК завантажує й ставить її.

Чому цьому можна довіряти:
  * пульт ходить лише HTTPS-ом на github.com, адреси файлів складає сам: репозиторій (controls.UPDATE_REPO),
    номер версії й ім'я файлу (лише латиниця, цифри, «.-_»);
  * розмір і SHA-256 кожного файлу звіряються з latest.json тієї самої версії;
  * версія може лише зростати;
  * архів розпаковується лише всередину своєї папки.

Як ставиться:
  * Windows (встановлена збірка): архів збірки розпаковується в %LOCALAPPDATA%\\PultPC-update,
    і вже нова версія сама ставить себе (winsetup.install_update): зупиняє цей пульт, копіює файли,
    запускає себе. Так оновлюється і сам Python у збірці.
  * Linux: файли пульта замінюються на нові, і пульт перезапускає сам себе.

Формат latest.json (його робить build_release.py):
  {"version": "2.2", "notes": "що нового", "files": {
      "windows": {"name": "PultPC-Windows.zip", "size": 123, "sha256": "…"},
      "linux":   {"name": "PultPC-Linux.zip",   "size": 123, "sha256": "…"},
      "apk":     {"name": "PultPC.apk",         "size": 123, "sha256": "…", "code": 20200, "needed": 20200}}}
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

from controls import UPDATE_REPO, VERSION, log, parse_version

MANIFEST = "latest.json"
FIRST_CHECK = 90          # с після запуску: не заважати старту системи
CHECK_EVERY = 6 * 3600    # далі — раз на 6 годин
MAX_MANIFEST = 64 * 1024
MAX_FILE = 300 * 1024 * 1024
MAX_UNPACKED = 1024 * 1024 * 1024
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}")
SHA_RE = re.compile(r"[0-9a-f]{64}")
KEEP = ("config.json", "server.log")  # дані пульта, які оновлення не чіпає
WIN_WORK = "PultPC-update"            # папка в %LOCALAPPDATA% для завантаженого оновлення


class UpdateError(Exception):
    """Помилка, яку варто показати людині."""


def describe(e: BaseException) -> str:
    if isinstance(e, UpdateError):
        return str(e)
    if isinstance(e, urllib.error.HTTPError):
        return f"GitHub відповів {e.code}"
    if isinstance(e, (urllib.error.URLError, OSError)):
        reason = getattr(e, "reason", None) or e
        return f"немає зв'язку з GitHub ({reason})"
    return repr(e)


def parse_manifest(data: bytes) -> dict:
    try:
        d = json.loads(data)
    except ValueError as e:
        raise UpdateError("Опис оновлення пошкоджений") from e
    if not isinstance(d, dict) or parse_version(d.get("version")) is None:
        raise UpdateError("Опис оновлення пошкоджений")
    files = {}
    for kind, f in (d.get("files") or {}).items():
        if kind not in ("windows", "linux", "apk") or not isinstance(f, dict):
            continue
        name, size, sha = f.get("name"), f.get("size"), str(f.get("sha256") or "").lower()
        if not (isinstance(name, str) and NAME_RE.fullmatch(name) and isinstance(size, int)
                and 0 < size <= MAX_FILE and SHA_RE.fullmatch(sha)):
            raise UpdateError("Опис оновлення пошкоджений")
        files[kind] = {"name": name, "size": size, "sha256": sha}
        if kind == "apk":
            for k in ("code", "needed"):  # needed — найстаріший застосунок, з яким працює сторінка нової версії
                if isinstance(f.get(k), int):
                    files[kind][k] = f[k]
    notes = d.get("notes")
    return {"version": d["version"], "notes": notes[:3000] if isinstance(notes, str) else "", "files": files}


def safe_extract(archive: Path, dest: Path) -> None:
    """Розпакувати zip, не випускаючи жодного файлу за межі dest."""
    with zipfile.ZipFile(archive) as z:
        infos = z.infolist()
        total = 0
        for info in infos:
            name = info.filename.replace("\\", "/")
            parts = PurePosixPath(name).parts
            if not parts or name.startswith("/") or ".." in parts or any(":" in p for p in parts):
                raise UpdateError("Архів оновлення пошкоджений")
            total += info.file_size
            if total > MAX_UNPACKED:
                raise UpdateError("Архів оновлення завеликий")
        for info in infos:
            target = dest.joinpath(*PurePosixPath(info.filename.replace("\\", "/")).parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out, 256 * 1024)
            if os.name != "nt" and (info.external_attr >> 16) & 0o111:
                os.chmod(target, 0o755)


def find_root(folder: Path, marker: str) -> Path:
    """Папка, де лежить marker (сам архів або єдина папка в ньому)."""
    for p in [folder, *sorted(d for d in folder.iterdir() if d.is_dir())]:
        if (p / marker).is_file():
            return p
    raise UpdateError("В архіві оновлення немає пульта")


class Updater:
    def __init__(self, root: Path, base_url: str | None = None, on_restart=None) -> None:
        self.root = root                      # папка server.py
        self.base = (base_url or f"https://github.com/{UPDATE_REPO}/releases").rstrip("/")
        self.on_restart = on_restart or (lambda: None)
        self._lock = threading.RLock()
        self._latest: dict | None = None
        self._checked: float | None = None
        self._state = "idle"                  # idle | downloading | installing | restarting | error
        self._progress: int | None = None
        self._error: str | None = None
        self._busy = False
        self.mode, self.reason = self._detect()

    # ------------------------------------------------------------ що це за встановлення

    def _detect(self) -> tuple[str | None, str]:
        if os.name == "nt":
            try:
                import winsetup

                if winsetup.is_installed():
                    return "windows", ""
            except Exception:  # noqa: BLE001
                pass
            return None, ("Сам оновлюється лише встановлений «Пульт ПК». Цей пульт запущено інакше, "
                          "тож нову версію постав вручну.")
        if (self.root / ".git").exists():
            return None, "Пульт запущено з git-репозиторію: онови його через git pull."
        if not os.access(self.root, os.W_OK):
            return None, f"Немає дозволу змінювати папку пульта ({self.root})."
        return "linux", ""

    # ------------------------------------------------------------ стан для телефону й сторінки на ПК

    def info(self) -> dict:
        with self._lock:
            latest = self._latest
            newer = bool(latest) and parse_version(latest["version"]) > parse_version(VERSION)
            manual = ""
            if newer and not self.mode:
                manual = self.reason
            elif newer and self.mode not in latest["files"]:
                manual = "Для цієї системи нової версії поки немає."
            return {
                "version": VERSION,
                "latest": latest["version"] if latest else None,
                "available": newer,
                "can_install": newer and self.mode is not None and self.mode in latest["files"],
                "notes": latest["notes"] if newer else "",
                # чи доведеться після ПК оновити й застосунок для Android (None — невідомо)
                "app_needed": latest["files"].get("apk", {}).get("needed") if newer else None,
                "manual": manual,
                "state": self._state,
                "progress": self._progress,
                "error": self._error,
                "checked": self._checked,
            }

    def _set(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self, "_" + k, v)

    # ------------------------------------------------------------ мережа

    def _open(self, url: str, timeout: float):
        req = urllib.request.Request(url, headers={"User-Agent": f"PultPC/{VERSION}", "Accept": "*/*"})
        r = urllib.request.urlopen(req, timeout=timeout)  # noqa: S310  адреси складаємо самі
        if self.base.startswith("https://") and not r.geturl().startswith("https://"):
            r.close()
            raise UpdateError("GitHub переадресував на незахищену адресу")
        return r

    def check(self) -> dict:
        """Спитати GitHub про останню версію. Повертає info(); помилка — UpdateError."""
        latest = self._fetch_manifest()
        with self._lock:
            self._latest, self._checked = latest, time.time()
            if self._state == "error" and not self._busy:
                self._state, self._error = "idle", None
        info = self.info()
        if info["available"]:
            log(f"Є оновлення пульта: {info['latest']} (зараз {VERSION})")
        return info

    def _fetch_manifest(self) -> dict | None:
        """latest.json останнього релізу; None — релізів ще немає."""
        try:
            with self._open(f"{self.base}/latest/download/{MANIFEST}", 20) as r:
                data = r.read(MAX_MANIFEST + 1)
            if len(data) > MAX_MANIFEST:
                raise UpdateError("Опис оновлення завеликий")
            latest = parse_manifest(data)
        except urllib.error.HTTPError as e:
            if e.code != 404:  # 404 — жодної версії ще не випущено
                raise UpdateError(f"Не вдалося перевірити оновлення: {describe(e)}") from e
            latest = None
        except UpdateError:
            raise
        except Exception as e:  # noqa: BLE001
            raise UpdateError(f"Не вдалося перевірити оновлення: {describe(e)}") from e
        return latest

    def start(self) -> None:
        """Перевіряти оновлення у фоні: трохи згодом після запуску, далі раз на 6 годин."""
        def loop() -> None:
            time.sleep(FIRST_CHECK)
            while True:
                try:
                    self.check()
                except UpdateError as e:
                    log(e)
                time.sleep(CHECK_EVERY)

        threading.Thread(target=loop, name="updates", daemon=True).start()
        if self.mode == "windows":  # прибрати те, що лишилося від попереднього оновлення
            timer = threading.Timer(120, self._cleanup_windows)
            timer.daemon = True
            timer.start()

    # ------------------------------------------------------------ встановлення

    def install(self) -> dict:
        """Почати оновлення у фоні (телефон стежить за ним через info())."""
        with self._lock:
            if self._busy:
                return self.info()
            latest = self._latest
            if not latest or parse_version(latest["version"]) <= parse_version(VERSION):
                raise UpdateError("Уже встановлено останню версію")
            if not self.mode:
                raise UpdateError(self.reason)
            file = latest["files"].get(self.mode)
            if not file:
                raise UpdateError("Для цієї системи нової версії немає")
            self._busy = True
            self._state, self._progress, self._error = "downloading", 0, None
        threading.Thread(target=self._run, args=(latest, file), name="update", daemon=True).start()
        return self.info()

    def _run(self, latest: dict, file: dict) -> None:
        try:  # свіжий latest.json: реліз могли виправити після останньої перевірки
            fresh = self._fetch_manifest()
            if fresh and parse_version(fresh["version"]) > parse_version(VERSION) and self.mode in fresh["files"]:
                latest, file = fresh, fresh["files"][self.mode]
                self._set(latest=fresh, checked=time.time())
        except UpdateError as e:
            log(e)
        version = latest["version"]
        log(f"Оновлюю пульт до {version}…")
        try:
            work = self._workdir()
            archive = work / file["name"]
            self._download(f"{self.base}/download/v{version}/{file['name']}", archive, file["size"], file["sha256"])
            self._set(state="installing", progress=None)
            files = work / "files"
            safe_extract(archive, files)
            archive.unlink()
            if self.mode == "windows":
                self._install_windows(files)
            else:
                self._install_linux(files, work)
        except Exception as e:  # noqa: BLE001
            text = describe(e) if isinstance(e, UpdateError) else f"Не вдалося оновити: {describe(e)}"
            log("Оновлення не вдалося:", text)
            self._set(state="error", error=text, progress=None, busy=False)

    def _workdir(self) -> Path:
        if self.mode == "windows":
            base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
            work = Path(base) / WIN_WORK
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True, exist_ok=True)
            return work
        return Path(tempfile.mkdtemp(prefix="pc-remote-update-"))

    def _download(self, url: str, dest: Path, size: int, sha256: str) -> None:
        digest = hashlib.sha256()
        got = 0
        with self._open(url, 60) as r, open(dest, "wb") as out:
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                if got > size:
                    raise UpdateError("Файл оновлення більший, ніж має бути. Спробуй пізніше.")
                digest.update(chunk)
                out.write(chunk)
                self._set(progress=min(99, got * 100 // size))
        if got != size or digest.hexdigest() != sha256:
            raise UpdateError("Файл оновлення завантажився з помилками. Спробуй ще раз.")
        self._set(progress=100)

    def _install_linux(self, files: Path, work: Path) -> None:
        src = find_root(files, "server.py")
        for f in sorted(src.rglob("*")):
            if not f.is_file() or "__pycache__" in f.parts:
                continue
            rel = f.relative_to(src)
            if len(rel.parts) == 1 and rel.name in KEEP:
                continue
            target = self.root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.update")
            shutil.copyfile(f, tmp)
            shutil.copymode(f, tmp)
            os.replace(tmp, target)  # кожен файл — цілим, навіть якщо щось піде не так посередині
        shutil.rmtree(work, ignore_errors=True)
        # скомпільовані старі модулі: Python звіряє їх із файлами лише за часом і розміром (до секунди),
        # тож «2.9.1» → «2.9.2», замінене в ту саму секунду, він міг би не помітити
        for cache in self.root.rglob("__pycache__"):
            shutil.rmtree(cache, ignore_errors=True)
        self._set(state="restarting")
        log("Файли оновлено, перезапускаю пульт…")
        self.on_restart()

    def _install_windows(self, files: Path) -> None:
        import winsetup

        root = find_root(files, "app/server.py")
        exe = root / winsetup.EXE_NAME
        if not exe.is_file():
            raise UpdateError("В архіві оновлення немає «Пульт ПК.exe»")
        # Нова версія ставить себе сама: зупинить цей пульт, скопіює файли, запустить себе.
        proc = winsetup._spawn([str(exe), str(root / "app" / "server.py"), "--install-update"], root / "app",
                               winsetup.DETACHED_PROCESS | winsetup.CREATE_NEW_PROCESS_GROUP)
        code = proc.wait()
        time.sleep(3)  # якщо все добре, цей процес уже завершується
        try:
            tail = (root / "update.log").read_text("utf-8", "replace").strip().splitlines()[-1]
        except (OSError, IndexError):
            tail = ""
        raise UpdateError("Не вдалося встановити оновлення" + (f": {tail}" if tail else f" (код {code})."))

    def _cleanup_windows(self) -> None:
        base = os.environ.get("LOCALAPPDATA")
        with self._lock:
            if self._busy or not base:
                return
        shutil.rmtree(Path(base) / WIN_WORK, ignore_errors=True)
