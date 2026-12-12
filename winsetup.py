"""Встановлення, запуск і видалення Пульта ПК на Windows (збірка з «Пульт ПК.exe»).

«Пульт ПК.exe» — це підписаний pythonw.exe від Python Software Foundation, лише перейменований.
Підпис від перейменування не змінюється, тож «Інтелектуальне керування програмами» його пропускає.
Подвійне клацання (запуск без скрипта) потрапляє сюди через sitecustomize.py:
  • запуск не з папки встановлення → встановити (скопіювати, автозапуск, меню «Пуск», «Програми»),
    запустити пульт у фоні й відкрити сторінку з QR-кодом;
  • запуск з папки встановлення (меню «Пуск») → переконатися, що пульт працює, і показати QR-код.
Видалення: Параметри → Програми → «Пульт ПК» (запускає server.py --uninstall).
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

try:
    import winreg
except ImportError:  # перевірки на Linux
    winreg = None  # type: ignore[assignment]

APP_NAME = "Пульт ПК"
EXE_NAME = "Пульт ПК.exe"
INSTALL_SUBDIR = "PultPC"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "PC Remote"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\PultPC"
DEFAULT_PORT = 8765
KEEP = ("config.json", "server.log")  # дані в app\, які переживають оновлення
FIREWALL_RULE = "Пульт ПК"

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000
MB_OK, MB_YESNO = 0x0, 0x4
MB_ICONERROR, MB_ICONQUESTION, MB_ICONINFORMATION = 0x10, 0x20, 0x40
MB_SETFOREGROUND, MB_TOPMOST = 0x10000, 0x40000
IDYES = 6
ERROR_ALREADY_EXISTS = 183

APP = Path(__file__).resolve().parent  # папка app\ (або папка проєкту, якщо без збірки)


class SetupError(Exception):
    """Помилка, яку треба показати людині у вікні."""


# ---------------------------------------------------------------- де що лежить

def exe_dir() -> Path:
    return Path(sys.executable).resolve().parent


def is_bundle() -> bool:
    """Чи запущено зі збірки «Пульт ПК.exe» (а не зі звичайного Python)."""
    root = exe_dir()
    return APP == root / "app" and any(root.glob("python3*._pth"))


def install_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Programs" / INSTALL_SUBDIR


def is_installed() -> bool:
    """Чи це встановлена копія (та, що запускається разом з Windows)."""
    return is_bundle() and _same(exe_dir(), install_dir())


def start_menu_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / "Microsoft" / "Windows" / "Start Menu" / "Programs"


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return False


def read_config(app_dir: Path) -> dict | None:
    try:
        cfg = json.loads((app_dir / "config.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return cfg if isinstance(cfg, dict) and cfg.get("key") else None


def _port(cfg: dict | None) -> int:
    port = (cfg or {}).get("port")
    return port if isinstance(port, int) else DEFAULT_PORT


# ---------------------------------------------------------------- вікна повідомлень

def message(text: str, flags: int = MB_ICONINFORMATION) -> int:
    if os.name != "nt":
        print(text)
        return IDYES
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.MessageBoxW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint)
    return user32.MessageBoxW(None, text, APP_NAME, flags | MB_SETFOREGROUND | MB_TOPMOST)


def ask(text: str) -> bool:
    return message(text, MB_YESNO | MB_ICONQUESTION) == IDYES


def fatal(error: BaseException) -> None:
    """Показати помилку, через яку не вдалося встановити чи запустити пульт."""
    text = str(error) if isinstance(error, SetupError) else f"Щось пішло не так: {error!r}"
    message(f"{text}\n\nСпробуй ще раз або перезавантаж комп'ютер.", MB_ICONERROR)


def _single_instance() -> bool:
    """Два швидкі подвійні клацання не мають встановлювати пульт двічі одночасно."""
    if os.name != "nt":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
    handle = kernel32.CreateMutexW(None, False, "Local\\PultPC-setup")  # звільниться, коли процес завершиться
    return bool(handle) and ctypes.get_last_error() != ERROR_ALREADY_EXISTS


# ---------------------------------------------------------------- зв'язок із запущеним пультом

def _open(req, timeout: float):
    return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout)


def hello(port: int) -> dict | None:
    try:
        with _open(f"http://127.0.0.1:{port}/api/hello", 1.5) as r:
            data = json.loads(r.read())
            return data if isinstance(data, dict) and data.get("ok") else None
    except (OSError, ValueError):
        return None


def quit_server(cfg: dict | None) -> bool:
    if not cfg:
        return False
    req = urllib.request.Request(f"http://127.0.0.1:{_port(cfg)}/api/quit", data=b"{}", method="POST",
                                 headers={"X-Key": str(cfg["key"]), "Content-Type": "application/json"})
    try:
        with _open(req, 3) as r:
            return r.status == 200
    except OSError:
        return False


def _wait(condition, timeout: float, step: float = 0.25) -> bool:
    end = time.monotonic() + timeout
    while True:
        if condition():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(step)


# ---------------------------------------------------------------- реєстр

def _reg_get(path: str, name: str) -> str | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            value = winreg.QueryValueEx(key, name)[0]
            return value if isinstance(value, str) else None
    except OSError:
        return None


def _reg_delete_value(path: str, name: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, name)
    except OSError:
        pass


def _previous_app_dirs() -> list[Path]:
    """Звідки пульт запускався разом з Windows досі (попередня версія з install.py чи інша папка)."""
    value = _reg_get(RUN_KEY, RUN_NAME) or ""
    dirs = []
    for part in re.findall(r'"([^"]+)"', value):
        if part.lower().endswith("server.py"):
            dirs.append(Path(part).parent)
    return dirs


def _folder_size_kb(folder: Path) -> int:
    total = 0
    for f in folder.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return min(total // 1024, 0xFFFFFFFF)


def register(root: Path, version: str) -> None:
    """Автозапуск, запис у «Програмах» (там же й видалення) і ярлик у меню «Пуск»."""
    exe, script = root / EXE_NAME, root / "app" / "server.py"
    icon = root / "app" / "web" / "icon.ico"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, f'"{exe}" "{script}"')
    values = {
        "DisplayName": APP_NAME,
        "DisplayVersion": version,
        "Publisher": APP_NAME,
        "DisplayIcon": str(icon if icon.exists() else exe),
        "InstallLocation": str(root),
        "InstallDate": time.strftime("%Y%m%d"),
        "UninstallString": f'"{exe}" "{script}" --uninstall',
        "QuietUninstallString": f'"{exe}" "{script}" --uninstall --quiet',
    }
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as key:
        for name, value in values.items():
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        for name in ("NoModify", "NoRepair"):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "EstimatedSize", 0, winreg.REG_DWORD, _folder_size_kb(root))
    # ярлик з дуже старої версії пульта, якщо був
    (start_menu_dir() / "Startup" / f"{APP_NAME}.lnk").unlink(missing_ok=True)
    try:
        make_shortcut(start_menu_dir() / f"{APP_NAME}.lnk", exe, icon, root,
                      "Показати QR-код для телефону")
    except OSError:
        pass  # без ярлика теж працює: QR-код завжди можна відкрити повторним запуском


def unregister() -> None:
    _reg_delete_value(RUN_KEY, RUN_NAME)
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except OSError:
        pass
    (start_menu_dir() / f"{APP_NAME}.lnk").unlink(missing_ok=True)
    (start_menu_dir() / "Startup" / f"{APP_NAME}.lnk").unlink(missing_ok=True)


# ---------------------------------------------------------------- ярлик (COM IShellLinkW через ctypes)

class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8)]


def _guid(text: str) -> _GUID:
    g = _GUID()
    ctypes.OleDLL("ole32").CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(g))
    return g


def _com_method(obj: ctypes.c_void_p, index: int, *argtypes, restype=None):
    """Метод COM-об'єкта за номером у його таблиці методів. HRESULT з помилкою стає OSError."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    proto = ctypes.WINFUNCTYPE(restype or ctypes.HRESULT, ctypes.c_void_p, *argtypes)
    fn = proto(vtable[index])
    return lambda *args: fn(obj, *args)


def make_shortcut(lnk: Path, target: Path, icon: Path, workdir: Path, description: str) -> None:
    """Справжній .lnk без PowerShell і сторонніх бібліотек (у режимі Smart App Control
    PowerShell не дає створювати COM-об'єкти, а Python через ctypes — може)."""
    ole32 = ctypes.OleDLL("ole32")
    try:
        ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    except OSError:
        pass  # COM у цьому потоці вже ініціалізовано інакше — теж підходить
    link = ctypes.c_void_p()
    ole32.CoCreateInstance(ctypes.byref(_guid("{00021401-0000-0000-C000-000000000046}")), None, 1,  # ShellLink
                           ctypes.byref(_guid("{000214F9-0000-0000-C000-000000000046}")),  # IShellLinkW
                           ctypes.byref(link))
    try:
        wstr = ctypes.c_wchar_p
        _com_method(link, 20, wstr)(str(target))                     # SetPath
        _com_method(link, 9, wstr)(str(workdir))                     # SetWorkingDirectory
        _com_method(link, 7, wstr)(description)                      # SetDescription
        if icon.exists():
            _com_method(link, 17, wstr, ctypes.c_int)(str(icon), 0)  # SetIconLocation
        persist = ctypes.c_void_p()
        _com_method(link, 0, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(  # QueryInterface
            ctypes.byref(_guid("{0000010B-0000-0000-C000-000000000046}")), ctypes.byref(persist))  # IPersistFile
        try:
            lnk.parent.mkdir(parents=True, exist_ok=True)
            _com_method(persist, 6, wstr, ctypes.c_int)(str(lnk), 1)  # Save
        finally:
            _com_method(persist, 2, restype=ctypes.c_ulong)()          # Release
    finally:
        _com_method(link, 2, restype=ctypes.c_ulong)()


# ---------------------------------------------------------------- файли

def _retry(fn, what: str, attempts: int = 24, delay: float = 0.5):
    """Файли щойно зупиненого пульта Windows відпускає не миттєво — пробуємо кілька разів."""
    for i in range(attempts):
        try:
            return fn()
        except OSError as e:
            if i == attempts - 1:
                raise SetupError(f"Не вдалося {what}.\n{e}") from e
            time.sleep(delay)


def _sync(src: Path, dst: Path, keep: tuple[str, ...] = ()) -> None:
    """Зробити dst копією src; файли з keep (у корені dst) не чіпати."""
    wanted = set()
    for f in src.rglob("*"):
        if "__pycache__" in f.parts or not f.is_file():
            continue
        rel = f.relative_to(src)
        if len(rel.parts) == 1 and rel.name in keep:
            continue
        wanted.add(rel)
        target = dst / rel
        _retry(lambda: target.parent.mkdir(parents=True, exist_ok=True), f"створити папку {target.parent}")
        _retry(lambda: shutil.copyfile(f, target), f"скопіювати {rel}")
    if not dst.exists():
        return
    for f in sorted(dst.rglob("*"), reverse=True):  # зайве з попередньої версії
        rel = f.relative_to(dst)
        try:
            if f.is_dir():
                if not any(f.iterdir()):
                    f.rmdir()
            elif rel not in wanted and "__pycache__" not in rel.parts and not (len(rel.parts) == 1 and rel.name in keep):
                f.unlink()
        except OSError:
            pass


def _unblock(folder: Path) -> None:
    """Прибрати позначку «завантажено з Інтернету» (Zone.Identifier), щоб автозапуск
    не питав щоразу «Запустити цей файл?»."""
    for f in [folder, *folder.rglob("*")]:
        try:
            os.remove(f"{f}:Zone.Identifier")
        except OSError:
            pass


def copy_bundle(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    me = Path(sys.executable).resolve()
    for item in src.iterdir():
        if item.is_dir():
            if item.name in ("app", "runtime"):
                _sync(item, dst / item.name, KEEP if item.name == "app" else ())
            continue
        if item.name == "update.log":  # журнал встановлення оновлення (install_update)
            continue
        # сам exe — завжди під своєю назвою, навіть якщо архіватор зіпсував кирилицю
        name = EXE_NAME if item.resolve() == me else item.name
        _retry(lambda: shutil.copyfile(item, dst / name), f"скопіювати {name}")
    _unblock(dst)


# ---------------------------------------------------------------- запуск пульта

def _spawn(args: list[str], cwd: Path, flags: int) -> subprocess.Popen:
    # без stdin/stdout/stderr: pythonw тоді пише лог у server.log
    try:
        return subprocess.Popen(args, cwd=str(cwd), creationflags=flags | CREATE_BREAKAWAY_FROM_JOB)
    except OSError:
        return subprocess.Popen(args, cwd=str(cwd), creationflags=flags)


def _log_tail(app_dir: Path, lines: int = 6) -> str:
    try:
        text = (app_dir / "server.log").read_text("utf-8", "replace").strip().splitlines()
    except OSError:
        return ""
    return "\n".join(text[-lines:])


def ensure_running(root: Path) -> int:
    """Запустити пульт у фоні, якщо він ще не працює. Повертає його порт."""
    app_dir = root / "app"
    cfg = read_config(app_dir)
    info = hello(_port(cfg))
    if info and cfg and info.get("id") == cfg.get("id"):
        return _port(cfg)
    proc = _spawn([str(root / EXE_NAME), str(app_dir / "server.py")], app_dir,
                  DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)

    def up() -> bool:
        current = read_config(app_dir)  # під час першого запуску config.json створює сам пульт
        found = current and hello(_port(current))
        return bool(found and found.get("id") == current.get("id")) or proc.poll() is not None

    _wait(up, 45)  # перший запуск повільний: Windows Defender перевіряє нові файли
    cfg = read_config(app_dir)
    if proc.poll() is None and cfg and hello(_port(cfg)):
        return _port(cfg)
    tail = _log_tail(app_dir)
    raise SetupError("Пульт не запустився." + (f"\n\nОстанні рядки server.log:\n{tail}" if tail else ""))


def open_connect_page(port: int) -> None:
    url = f"http://127.0.0.1:{port}/connect"
    try:
        os.startfile(url)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        import webbrowser

        webbrowser.open(url)


# ---------------------------------------------------------------- сценарії

def _version() -> str:
    try:
        sys.path.insert(0, str(APP))
        from controls import VERSION

        return VERSION
    except Exception:  # noqa: BLE001
        return "1.0"


def install(src: Path, quiet: bool = False) -> None:
    """Поставити збірку з папки src у %LOCALAPPDATA%\\Programs\\PultPC і запустити.
    quiet — оновлення, яке завантажив сам пульт: без вікон і без сторінки з QR-кодом."""
    dst = install_dir()
    # 1. Зупинити пульт, що вже працює: встановлений раніше або запущений через install.py.
    previous = [d for d in _previous_app_dirs() if not _same(d, dst / "app")]
    for d in [dst / "app", *previous]:
        cfg = read_config(d)
        if cfg and quit_server(cfg):
            _wait(lambda: hello(_port(cfg)) is None, 10)
    # 2. Скопіювати в %LOCALAPPDATA%\Programs\PultPC: папку з архіву потім можна видалити.
    copy_bundle(src, dst)
    # 3. Телефон, який уже керував цим ПК, має працювати й далі: беремо ключ від попередньої версії.
    if not (dst / "app" / "config.json").exists():
        for d in previous:
            if read_config(d):
                shutil.copyfile(d / "config.json", dst / "app" / "config.json")
                break
    register(dst, _version())
    port = ensure_running(dst)
    if not quiet:
        open_connect_page(port)


def install_update() -> int:
    """server.py --install-update: нова версія, яку завантажив і розпакував пульт (updater.py),
    ставить себе на місце старої. Вікон не показує: хід і помилки — в update.log поруч із собою."""
    log = exe_dir() / "update.log"

    def note(text: str) -> None:
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write(time.strftime("%H:%M:%S ") + text + "\n")
        except OSError:
            pass

    if not _single_instance():
        note("Інше встановлення вже триває")
        return 1
    note(f"Встановлюю оновлення {_version()} з {exe_dir()}")
    try:
        install(exe_dir(), quiet=True)
        note("Готово")
        return 0
    except Exception as e:  # noqa: BLE001
        note(f"Помилка: {e}".replace("\n", " "))
        try:  # повернути пульт до роботи, хай і в старій версії
            ensure_running(install_dir())
        except Exception as e2:  # noqa: BLE001
            note(f"Пульт не запустився: {e2}".replace("\n", " "))
        return 1


def main() -> int:
    """Подвійне клацання на «Пульт ПК.exe» (запуск без скрипта)."""
    if os.name != "nt":
        print("Це встановлювач для Windows.")
        return 1
    if not _single_instance():
        return 0
    try:
        root = exe_dir()
        if _same(root, install_dir()):
            open_connect_page(ensure_running(root))
        else:
            install(root)
    except Exception as e:  # noqa: BLE001
        fatal(e)
        return 1
    return 0


def uninstall(quiet: bool = False) -> int:
    """Параметри → Програми → «Пульт ПК» → Видалити (а також server.py --uninstall)."""
    if not quiet and not ask("Видалити «Пульт ПК» з цього комп'ютера?\n\n"
                             "Телефон більше не зможе ним керувати."):
        return 0
    cfg = read_config(APP)
    if quit_server(cfg):
        _wait(lambda: hello(_port(cfg)) is None, 10)
    if winreg:
        unregister()
    folder = exe_dir()
    if is_installed() and (folder / EXE_NAME).exists():
        # Папку видаляє cmd.exe через кілька секунд, коли цей процес уже завершиться.
        temp = os.environ.get("TEMP") or os.environ.get("SystemRoot") or "C:\\"
        subprocess.Popen(f'cmd.exe /d /c ping -n 4 127.0.0.1 >nul & rmdir /s /q "{folder}"',
                         cwd=temp, creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not quiet:
        message("«Пульт ПК» видалено.")
    return 0


# ---------------------------------------------------------------- для сторінки з QR-кодом

def _powershell(command: str, timeout: float = 20) -> str:
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                         capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                         creationflags=CREATE_NO_WINDOW).stdout
    # перенаправлений вивід PowerShell — у кодовій сторінці OEM (для української — cp866)
    for enc in ("utf-8", "oem"):
        try:
            return out.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return out.decode("latin-1")


def network_profiles() -> list[dict]:
    """Тип мережі (Public/Private/DomainAuthenticated) для кожного підключення з його IPv4-адресою."""
    text = _powershell(
        "Get-NetConnectionProfile | ForEach-Object { "
        "$ip = (Get-NetIPAddress -InterfaceIndex $_.InterfaceIndex -AddressFamily IPv4 "
        "-ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress; "
        "'{0}|{1}|{2}|{3}' -f $_.NetworkCategory, $ip, $_.InterfaceAlias, $_.Name }")
    result = []
    for line in text.splitlines():
        parts = line.strip().split("|", 3)
        if len(parts) == 4 and parts[0]:
            result.append({"category": parts[0], "ip": parts[1], "alias": parts[2], "name": parts[3]})
    return result


def open_network_settings() -> None:
    os.startfile("ms-settings:network-status")  # type: ignore[attr-defined]


def fix_firewall(program: str) -> bool:
    """Прибрати правила брандмауера, що блокують пульт, і дозволити його в домашніх мережах.
    Потрібні права адміністратора: Windows покаже запит «Дозволити вносити зміни?»."""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteW.restype = ctypes.c_void_p
    shell32.ShellExecuteW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                      ctypes.c_wchar_p, ctypes.c_int)
    rule = f'program="{program}"'
    params = (f'/d /c netsh advfirewall firewall delete rule name=all {rule} & '
              f'netsh advfirewall firewall add rule name="{FIREWALL_RULE}" dir=in action=allow {rule} '
              f'enable=yes profile=private,domain')
    return (shell32.ShellExecuteW(None, "runas", "cmd.exe", params, None, 0) or 0) > 32
