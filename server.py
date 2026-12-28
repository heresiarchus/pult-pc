#!/usr/bin/env python3
"""Пульт ПК: яскравість монітора, звук і YouTube з телефону через Wi-Fi. Windows і Linux.

    python server.py                 запуск (посилання для телефону буде в консолі)
    python server.py --qr            ще й відкрити на ПК сторінку з QR-кодом
    python server.py --name "Ноут"   як цей ПК називатиметься в перемикачі на телефоні
    python server.py --demo          нічого не керувати, лише показувати натискання
    python server.py --autostart on  запускати разом із системою, у фоні (off — вимкнути)
    python server.py --stop          зупинити пульт, що працює у фоні
    python server.py --new-key       новий ключ (старі посилання перестануть працювати)

На Windows зручніше збірка «Пульт ПК.exe» (build_windows.py): Python ставити не треба,
встановлення — подвійне клацання, видалення — через Параметри → Програми.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
WEB = HERE / "web"
CONFIG_PATH = HERE / "config.json"
DEFAULT_PORT = 8765
DISCOVERY_PORT = 8765  # UDP: пошук інших пультів у мережі (TCP і UDP порти не заважають один одному)
DISCOVERY_MAGIC = b"PCREMOTE?1"

if sys.stderr is None:  # pythonw (фоновий запуск): консолі немає, лог пишемо у файл
    sys.stderr = sys.stdout = open(HERE / "server.log", "w", encoding="utf-8", buffering=1)

sys.path.insert(0, str(HERE))
from controls import (ACTIONS, APP_NEEDED, VERSION, ControlError, key_ops, log, make_backend,  # noqa: E402
                      pointer_ops, session_env, shared_url, version_code)
from lamp import LampError, LampService  # noqa: E402
from updater import Updater, UpdateError  # noqa: E402

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
}
UNAUTHORIZED = {"ok": False, "error": "Ключ не підходить. Відскануй QR-код на ПК ще раз."}
APK = WEB / "pult.apk"  # застосунок для Android (build_android.py)
# Надіслане з телефона відео, яке ще не грало: браузер (Firefox, Chrome) віддає медіакнопки вкладці, що останньою
# почала грати, тобто попередньому відео. Поки нове не заграє, кнопки відтворення й перемотки йдуть клавішами
# YouTube у його вкладку (вона активна). Що яка кнопка натискає:
TAB_ACTIONS = {"media_play_pause": "yt_play", "yt_play": "yt_play", "yt_back": "yt_back", "yt_forward": "yt_forward",
               "media_next": "yt_next", "media_prev": "yt_prev"}
SHARED_TTL = 3600  # с: довше вважати надіслане відео «новим» не варто — людина вже могла взятися за інше
# «wait»: false у /api/open (кнопка «На ПК» у шторці телефона): відповідаємо, щойно браузер запущено, не чекаючи,
# чи заграло відео. Довше за стільки секунд не чекаємо й запуску (на Windows перший виклик медіасесій повільний)
QUICK_OPEN_S = 6.0
PAGE_SIG = WEB / "page-sig.json"  # підпис сторінки пульта ключем застосунку (build_android.py)


def page_signature() -> dict | None:
    """Підпис web/index.html цієї версії: {"code", "sig"}. З ним застосунок для Android бере нову сторінку
    пульта у ПК без перевстановлення (і перевіряє, що її підписано тим самим ключем, що й сам застосунок).
    Немає підпису (пульт з git) чи він від іншої версії — сторінки не пропонуємо."""
    try:
        d = json.loads(PAGE_SIG.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or d.get("code") != version_code() or not isinstance(d.get("sig"), str):
        return None
    if not re.fullmatch(r"[A-Za-z0-9+/=]{16,2048}", d["sig"]):
        return None
    return {"code": d["code"], "sig": d["sig"]}
HOST_RE = re.compile(r"^(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\]):\d{1,5}$")


class BadRequest(Exception):
    pass


class NotFound(Exception):
    pass


# ---------------------------------------------------------------- налаштування

def load_config(new_key: bool = False, name: str | None = None) -> tuple[dict, bool]:
    cfg: dict = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text("utf-8"))
        except (OSError, ValueError):
            cfg = {}
    first_run = not cfg.get("key")
    changed = False
    if first_run or new_key:
        cfg["key"] = secrets.token_urlsafe(9)
        changed = True
    if not isinstance(cfg.get("port"), int):
        cfg["port"] = DEFAULT_PORT
        changed = True
    if not cfg.get("id"):
        cfg["id"] = secrets.token_hex(4)
        changed = True
    if not isinstance(cfg.get("keep_awake_minutes"), int):
        cfg["keep_awake_minutes"] = 30  # Windows: скільки ПК не засинає після останнього натискання на телефоні
        changed = True
    if name or not cfg.get("name"):
        cfg["name"] = (name or socket.gethostname() or "Мій ПК").strip()[:40]
        changed = True
    if changed:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), "utf-8")
    return cfg, first_run


_config_lock = threading.Lock()


def save_config_value(name: str, value) -> None:
    """Записати одне поле в config.json, не чіпаючи решти (запис через тимчасовий файл)."""
    with _config_lock:
        try:
            cfg = json.loads(CONFIG_PATH.read_text("utf-8"))
        except (OSError, ValueError):
            cfg = {}
        cfg[name] = value
        tmp = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), "utf-8")
        os.replace(tmp, CONFIG_PATH)


# Інтерфейси Linux, до яких телефон з Wi-Fi не дістанеться: контейнери, віртуалки, VPN.
NOT_LAN = ("docker", "br-", "veth", "virbr", "lxcbr", "lxdbr", "incusbr", "cni", "podman", "flannel", "vnet",
           "tun", "tap", "wg", "tailscale", "zt", "nordlynx", "proton", "mullvad", "ppp", "vboxnet", "vmnet")
SYS_NET = Path("/sys/class/net")


def route_ip() -> str | None:
    """Адреса, з якої ПК пішов би в мережу (зазвичай Wi-Fi чи кабель, але з VPN — адреса VPN)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # пакети не надсилаються, лише вибір інтерфейсу
            return s.getsockname()[0]
    except OSError:
        return None


def linux_ifaces() -> list[tuple[str, str]]:
    """(інтерфейс, IPv4) для ввімкнених інтерфейсів Linux, без loopback."""
    import fcntl
    import struct

    found = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _, name in socket.if_nameindex():
            req = struct.pack("256s", name.encode()[:15])
            try:
                flags = struct.unpack("H", fcntl.ioctl(s.fileno(), 0x8913, req)[16:18])[0]  # SIOCGIFFLAGS
                if flags & 0x8 or flags & 0x41 != 0x41:  # loopback, або не IFF_UP і IFF_RUNNING
                    continue
                found.append((name, socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, req)[20:24])))  # SIOCGIFADDR
            except OSError:
                continue  # без IPv4
    return found


def home_rank(ip: str) -> int:
    """Домашні роутери роздають 192.168.x.x, VPN і контейнери частіше беруть 10.x і 172.16–31.x."""
    a, b = (int(x) for x in ip.split(".")[:2])
    if a == 192 and b == 168:
        return 0
    if a == 10:
        return 1
    if a == 172 and 16 <= b <= 31:
        return 2
    return 3


def lan_ips() -> list[str]:
    """IP-адреси ПК у локальній мережі; перша — та, яку найпевніше бачить телефон (вона й у QR-коді).

    Основний маршрут не завжди веде в домашню мережу: з увімкненим VPN він іде через VPN, і телефон
    за такою адресою ПК не знайде. Тож на Linux спершу справжні мережеві карти (Wi-Fi, кабель),
    потім інші інтерфейси (міст для віртуалок теж буває домашньою мережею), а VPN і контейнери — в кінці.
    """
    route = route_ip()
    tiers: dict[str, int] = {}
    if sys.platform.startswith("linux"):
        try:
            for name, ip in linux_ifaces():
                physical = (SYS_NET / name / "device").exists()
                tiers.setdefault(ip, 2 if name.startswith(NOT_LAN) else 0 if physical else 1)
        except OSError:
            pass
    if route and route not in tiers:
        tiers[route] = 0 if not tiers else 2
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            tiers.setdefault(info[4][0], 0 if os.name == "nt" else 1)
    except OSError:
        pass
    ips = [ip for ip in tiers if not ip.startswith(("127.", "169.254.", "0."))]
    if os.name == "nt":  # як і раніше: спершу основний маршрут
        ips.sort(key=lambda ip: ip != route)
    else:
        ips.sort(key=lambda ip: (tiers[ip], ip != route, home_rank(ip)))
    return ips or ["127.0.0.1"]


# ---------------------------------------------------------------- яскравість і таймер

class BrightnessService:
    """Усі звернення до моніторів — з одного потоку: DDC/CI повільний і не любить паралельності.

    Запис яскравості важливіший за все інше: поки повзунок рухається, телефон шле багато значень,
    застосовуємо лише останнє — і одразу, навіть посеред читання (між моніторами). Читання буває
    повільним, тож телефон на нього майже не чекає: отримує останні відомі значення (вже з тими,
    що щойно виставили), а свіжі прийдуть під час наступного оновлення.
    """

    WAIT_FIRST = 2.5  # перше читання: показати ще нічого, тож чекаємо довше
    WAIT = 0.3        # далі — відповідаємо майже одразу тим, що знаємо
    REREAD = 3.0      # с: частіше не перечитуємо (телефон питає стан кілька разів поспіль)

    def __init__(self, backend) -> None:
        self._backend = backend
        self._cv = threading.Condition()
        self._pending: dict[int | None, int] = {}   # що виставити (останнє значення перемагає)
        self._jobs: list[tuple] = []                 # увімкнути/вимкнути монітор тощо
        self._read_future: Future | None = None
        self._read_wanted = False
        self._read_done_at = 0.0
        self._known: list[dict] | None = None        # останній прочитаний список; None — ще не читали
        self._set_at: dict[int | None, tuple[int, float]] = {}  # що й коли виставили з телефона
        self.last_error: str | None = None
        threading.Thread(target=self._run, daemon=True, name="brightness").start()

    def prefetch(self) -> None:
        """Прочитати монітори одразу після запуску, щоб телефон не чекав на перше читання."""
        self._request_read(force=True)

    # --- робочий потік
    def _run(self) -> None:
        self._backend.thread_init()
        while True:
            with self._cv:
                while not (self._pending or self._jobs or self._read_wanted):
                    self._cv.wait()
                job = self._jobs.pop(0) if not self._pending and self._jobs else None
                read = None
                if not self._pending and job is None:
                    self._read_wanted = False
                    read = self._read_future
            if job is not None:
                fn, args, fut = job
                try:
                    fut.set_result(fn(*args))
                except BaseException as e:  # noqa: BLE001
                    fut.set_exception(e)
            elif read is not None:
                self._do_read(read)
            else:
                self._apply()

    def _apply(self) -> None:
        with self._cv:
            pending, self._pending = self._pending, {}
        for display, value in pending.items():
            try:
                self._backend.set_brightness(display, value)
                self.last_error = None
            except Exception as e:  # noqa: BLE001
                self.last_error = f"Не вдалося змінити яскравість: {e}"
                log(self.last_error)

    def _between(self) -> None:
        """Викликає бекенд між моніторами під час читання: нове значення з повзунка не чекає кінця читання."""
        if self._pending:
            self._apply()

    def _do_read(self, fut: Future) -> None:
        started = time.monotonic()
        try:
            result = self._backend.monitors(between=self._between)
        except BaseException as e:  # noqa: BLE001
            with self._cv:
                self._read_done_at = time.monotonic()
            fut.set_exception(e)
            return
        with self._cv:
            for m in result:  # поки читали, з телефона могли виставити нове — воно новіше за прочитане
                cands = (self._set_at.get(m.get("index")), self._set_at.get(None))
                newer = [v for v in cands if v and v[1] > started]
                if newer and not m.get("off") and m.get("brightness") is not None:
                    m["brightness"] = max(newer, key=lambda v: v[1])[0]
            self._known = result
            self._read_done_at = time.monotonic()
        fut.set_result(result)

    def _request_read(self, force: bool = False) -> Future:
        with self._cv:
            if self._read_future is not None and not self._read_future.done():
                return self._read_future
            if (not force and self._known is not None
                    and time.monotonic() - self._read_done_at < self.REREAD):
                done: Future = Future()
                done.set_result(self._known)
                return done
            self._read_future = Future()
            self._read_wanted = True
            self._cv.notify_all()
            return self._read_future

    def _copy(self, items: list[dict] | None) -> list[dict] | None:
        with self._cv:
            return None if items is None else [dict(m) for m in items]

    def monitors(self, wait: float | None = None) -> tuple[list[dict] | None, bool]:
        """(монітори, чи читання ще триває). Якщо свіжі дані не встигли, — попередні
        (None, коли ще жодного разу не прочиталося)."""
        future = self._request_read()
        if wait is None:
            wait = self.WAIT if self._known is not None else self.WAIT_FIRST
        try:
            return self._copy(future.result(wait)), False
        except FutureTimeout:
            return self._copy(self._known), True

    def set(self, display: int | None, value: int) -> None:
        now = time.monotonic()
        with self._cv:
            if display is None:
                self._pending.clear()
            self._pending[display] = value
            self._set_at[display] = (value, now)
            for m in self._known or []:  # телефон одразу бачить нове значення, без читання
                if (display is None or m.get("index") == display) and not m.get("off") \
                        and m.get("brightness") is not None:
                    m["brightness"] = value
            self._cv.notify_all()

    def _submit(self, fn, *args) -> Future:
        fut: Future = Future()
        with self._cv:
            self._jobs.append((fn, args, fut))
            self._cv.notify_all()
        return fut

    def power(self, display: int, on: bool, wait: float = 15) -> None:
        """Вимкнути/увімкнути один монітор. Чекаємо результат, щоб телефон показав помилку, якщо що."""
        if not hasattr(self._backend, "set_power"):
            raise ControlError("Цей ПК не вміє вимикати монітори окремо")
        future = self._submit(self._backend.set_power, display, on)
        try:
            future.result(wait)
        except FutureTimeout:
            pass  # монітор відповідає повільно; стан телефон побачить під час наступного оновлення
        except ControlError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ControlError(f"Не вдалося {'увімкнути' if on else 'вимкнути'} монітор: {e or type(e).__name__}")
        finally:
            with self._cv:
                self._read_done_at = 0.0  # стан змінився — наступне оновлення перечитає монітори

    def power_restore(self) -> None:
        """Увімкнути монітори, вимкнені окремо (кнопка «Увімкнути»)."""
        if hasattr(self._backend, "power_restore"):
            self._submit(self._safe, self._backend.power_restore)

    @staticmethod
    def _safe(fn) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            log("Не вдалося увімкнути монітори:", e)


class SleepTimer:
    def __init__(self, on_fire) -> None:
        self._on_fire = on_fire
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._deadline: float | None = None

    def start(self, minutes: int) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
            self._timer = self._deadline = None
            if minutes > 0:
                self._deadline = time.time() + minutes * 60
                self._timer = threading.Timer(minutes * 60, self._fire)
                self._timer.daemon = True
                self._timer.start()
        log(f"Таймер сну: {minutes} хв" if minutes > 0 else "Таймер сну скасовано")

    def remaining(self) -> int | None:
        with self._lock:
            return None if self._deadline is None else max(0, round(self._deadline - time.time()))

    def _fire(self) -> None:
        with self._lock:
            self._timer = self._deadline = None
        log("Таймер сну: присипляю ПК")
        try:
            self._on_fire()
        except Exception as e:  # noqa: BLE001
            log("Не вдалося приспати ПК:", e)


# ---------------------------------------------------------------- пошук інших ПК

class Discovery:
    """Пульти в одній мережі знаходять один одного широкомовним UDP-запитом.

    Відповідь містить лише ім'я, систему й порт; ключі доступу мережею не ходять.
    """

    def __init__(self, app: "App") -> None:
        self.app = app

    def start(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", DISCOVERY_PORT))
        except OSError as e:
            log(f"Пошук інших ПК у мережі вимкнено ({e}).")
            return
        threading.Thread(target=self._serve, args=(sock,), daemon=True).start()

    def _serve(self, sock: socket.socket) -> None:
        reply = json.dumps(self.app.hello()).encode("utf-8")
        while True:
            try:
                data, addr = sock.recvfrom(512)
                if data == DISCOVERY_MAGIC:
                    sock.sendto(reply, addr)
            except OSError:
                time.sleep(1)

    def scan(self, timeout: float = 0.8) -> list[dict]:
        targets = {"255.255.255.255"}
        for ip in lan_ips():
            if not ip.startswith("127."):
                targets.add(ip.rsplit(".", 1)[0] + ".255")  # для мереж /24, коли загальна розсилка не йде
        found: dict[str, dict] = {}
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.1)
            for target in targets:
                try:
                    sock.sendto(DISCOVERY_MAGIC, (target, DISCOVERY_PORT))
                except OSError:
                    pass
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                try:
                    data, (ip, _port) = sock.recvfrom(1024)
                    info = json.loads(data)
                    if not isinstance(info, dict) or info.get("id") in (None, self.app.id):
                        continue
                    found[str(info["id"])] = {
                        "id": str(info["id"])[:16], "name": str(info.get("name", ""))[:40],
                        "os": str(info.get("os", ""))[:10], "base": f"http://{ip}:{int(info['port'])}",
                    }
                except socket.timeout:
                    continue
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        return sorted(found.values(), key=lambda p: p["name"].lower())


# ---------------------------------------------------------------- тип мережі (Windows)

class NetworkCheck:
    """У мережі з типом «Загальнодоступна» (Public) Windows не пускає телефон до ПК,
    і це найчастіша причина, чому пульт «не відкривається». Перевіряємо у фоні:
    PowerShell запускається з секунду, а сторінка з QR-кодом питає щокілька секунд."""

    TTL = 15

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._result: dict | None = None
        self._checked = -1e9
        self._busy = False

    def get(self) -> dict | None:
        if os.name != "nt":
            return None
        with self._lock:
            if time.monotonic() - self._checked > self.TTL and not self._busy:
                self._busy = True
                threading.Thread(target=self._refresh, daemon=True).start()
            return self._result

    def _refresh(self) -> None:
        result = None
        try:
            import winsetup

            ip = lan_ips()[0]
            for profile in winsetup.network_profiles():
                if profile["ip"] == ip:  # мережа, через яку телефон бачить цей ПК
                    result = {"public": profile["category"] == "Public",
                              "name": (profile["name"] or profile["alias"])[:60]}
                    break
        except Exception as e:  # noqa: BLE001
            log("Не вдалося перевірити тип мережі:", e)
        with self._lock:
            self._result, self._checked, self._busy = result, time.monotonic(), False


# ---------------------------------------------------------------- логіка

OLD_APP_NOTE = ("Є новий застосунок «Пульт ПК», зареєстрований у Google, а цей більше не оновлюватиметься. "
                "Встанови новий один раз: відкрий на ПК сторінку з QR-кодом (Linux — ./start.sh, Windows — "
                "Пуск → «Пульт ПК»), наведи на неї звичайну камеру телефона й у браузері натисни «Встановити». "
                "Новий застосунок одразу знатиме цей ПК і сам запропонує видалити старий.")


def open_on_screen(url: str) -> None:
    """Відкрити сторінку в браузері на екрані ПК."""
    if os.name == "nt":
        if not webbrowser.open(url):
            raise ControlError("Не вдалося відкрити браузер на ПК")
        return
    env = session_env()
    for cmd in (["xdg-open", url], ["gio", "open", url]):
        try:
            subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
            return
        except OSError:
            continue
    raise ControlError("Не вдалося відкрити браузер на ПК. Відкрий сторінку з QR-кодом сам: ./start.sh")


class App:
    def __init__(self, backend, cfg: dict, port: int) -> None:
        self.backend = backend
        self.key = cfg["key"]
        self.id = cfg["id"]
        self.name = cfg["name"]
        self.port = port
        self.brightness = BrightnessService(backend)
        self.sleep = SleepTimer(lambda: backend.action("sleep_now"))
        self.discovery = Discovery(self)
        self.network = NetworkCheck()
        self.updater = Updater(HERE, base_url=cfg.get("update_url"), on_restart=self.restart)
        self.lamps = LampService(cfg.get("lamps") or [], lambda lamps: save_config_value("lamps", lamps), lan_ips)
        self.stop = lambda: None
        self.restart_requested = False
        self.phone_seen: float | None = None  # коли телефон востаннє звертався до пульта
        self._shared_until = 0.0              # до коли медіакнопки керують надісланим відео клавішами (TAB_ACTIONS)
        self._open_seq = 0                    # яке надіслане посилання останнє (відкриття можуть перекриватися)
        self._volume_error = ""               # остання помилка читання гучності (щоб не писати її щоразу)
        self._qr_shown = -1e9                 # коли востаннє показували QR-код на прохання телефона
        minutes = cfg.get("keep_awake_minutes", 30)
        self.keep_awake_s = max(0, min(int(minutes), 24 * 60)) * 60 if isinstance(minutes, int) else 1800

    def on_remote(self) -> None:
        """Запит із ключем з іншого пристрою: телефон підключено, і ПК поки не має засинати."""
        self.phone_seen = time.time()
        keep_awake = getattr(self.backend, "keep_awake", None)
        if keep_awake and self.keep_awake_s:
            keep_awake(self.keep_awake_s)

    def show_qr(self) -> None:
        """Застосунок на телефоні просить показати QR-код, щоб відсканувати його своєю камерою.
        Ключа телефон ще не знає, тож це без ключа, але сторінка з QR-кодом відкривається лише
        на екрані самого ПК: відсканувати її може тільки той, хто поруч. Не частіше ніж раз на 10 с."""
        now = time.monotonic()
        if now - self._qr_shown < 10:
            return
        self._qr_shown = now
        url = f"http://127.0.0.1:{self.port}/connect"
        if self.backend.demo:
            log(f"Демо: телефон попросив показати QR-код ({url})")
            return
        log("Телефон попросив показати QR-код: відкриваю сторінку з ним")
        open_on_screen(url)

    def hello(self) -> dict:
        """Відкрита інформація про ПК (без ключа) — для перемикача й пошуку в мережі."""
        return {"id": self.id, "name": self.name, "os": self.backend.os_id, "port": self.port, "version": VERSION}

    def restart(self) -> None:
        """Після оновлення на Linux: зупинити сервер, і main() запустить пульт заново (вже новий)."""
        self.restart_requested = True
        threading.Thread(target=self.stop, daemon=True).start()

    def update(self, action) -> dict:
        """Кнопки «Перевірити оновлення» й «Оновити» (з телефона чи зі сторінки на ПК)."""
        try:
            if action == "check":
                return self.updater.check()
            if action == "install":
                return self.updater.install()
        except UpdateError as e:
            raise ControlError(str(e)) from e
        raise BadRequest("action")

    def urls(self) -> list[str]:
        return [f"http://{ip}:{self.port}/?k={self.key}" for ip in lan_ips()]

    def state(self, old_app: bool = False) -> dict:
        """old_app — запит зі старого застосунку для Android (до 2.8, ua.pultpc.app)."""
        monitors: list[dict] = []
        reading = stale = False
        error = None
        try:
            found, busy = self.brightness.monitors()
            monitors = found or []
            reading = busy and found is None  # перше читання ще триває: телефон спитає ще раз
            stale = busy and found is not None  # показуємо відоме, свіже ще читається
        except ControlError as e:
            error = str(e)
        except Exception as e:  # noqa: BLE001
            error = f"Не вдалося прочитати яскравість: {e or type(e).__name__}"
        warnings = self.backend.warnings()
        apk_code = version_code() if APK.is_file() else None  # застосунок, який роздає цей ПК
        if old_app and apk_code:
            # новий застосунок має іншу назву пакета: старий «оновитися» в нього не може, тож кнопки «Оновити»
            # не показуємо, а пояснюємо, як поставити новий
            warnings = [OLD_APP_NOTE, *warnings]
            apk_code = None
        return {
            "ok": True,
            **self.hello(),
            "warnings": warnings,
            "monitors": monitors,
            "monitors_pending": reading,
            "monitors_stale": stale,
            "brightness_error": error or self.brightness.last_error,
            "sleep_in": self.sleep.remaining(),
            "platform": self.backend.name,
            "demo": self.backend.demo,
            "touchpad": hasattr(self.backend, "pointer"),
            "apk": APK.is_file(),
            "apk_code": apk_code,
            # сторінка пульта, яку застосунок може взяти тут без перевстановлення, і найстаріший застосунок,
            # з яким вона працює (старіший треба оновити)
            "page_code": (page_signature() or {}).get("code"),
            "app_needed": version_code(APP_NEEDED),
            "update": self.updater.info(),
            "lamps": self.lamps.states(),  # збережений стан; свіжий телефон дочитає з /api/lamp
            "volume": self.volume(),
            # False — пульт сам не запуститься після входу в систему: телефон запропонує ввімкнути автозапуск
            "autostart": None if self.backend.demo else autostart_state(),
        }

    def volume(self) -> dict | None:
        """Гучність ПК для крутилок і шкали на телефоні; None — цей ПК її не показує."""
        get = getattr(self.backend, "volume", None)
        if not get:
            return None
        try:
            return get()
        except ControlError as e:
            if str(e) != self._volume_error:  # раз, а не на кожен запит
                self._volume_error = str(e)
                log("Не вдалося прочитати гучність:", e)
            return None

    def _open(self, url: str, wait: bool) -> dict:
        """Відкрити посилання в браузері ПК. wait=False — відповісти, щойно браузер запущено: чи заграло відео,
        тоді не знаємо, і ▶ до його першого запуску йде клавішею в нову вкладку (TAB_ACTIONS)."""
        video = url.startswith("https://www.youtube.com/watch?")
        self._open_seq += 1
        seq = self._open_seq
        # ще поки браузер відкриває відео (і ми чекаємо, чи заграє), ▶ на телефоні — уже для нього
        self._shared_until = time.monotonic() + SHARED_TTL if video else 0.0

        def finish(result: dict | None) -> None:
            # заграло саме (чи не знаємо) — медіакнопки вже його; не вийшло — теж як завжди
            if seq == self._open_seq and (result is None or result.get("playing") is not False):
                self._shared_until = 0.0

        if wait:
            try:
                result = self.backend.open_url(url, video=video)
            except BaseException:
                finish(None)
                raise
            finish(result)
            return result

        started = threading.Event()
        box: dict = {}

        def launched(browser: str | None) -> None:
            box["browser"] = browser
            started.set()

        def run() -> None:
            try:
                box["result"] = self.backend.open_url(url, video=video, launched=launched)
            except BaseException as e:
                box["error"] = e
                if started.is_set():  # телефонові вже відповіли — лишається тільки записати
                    log("Не вдалося відкрити посилання:", e)
            finally:
                finish(box.get("result"))
                started.set()

        threading.Thread(target=run, name="open-url", daemon=True).start()
        started.wait(QUICK_OPEN_S)
        if "error" in box:
            raise box["error"]
        if "result" in box:
            return box["result"]
        return {"browser": box.get("browser"), "playing": None}

    def _tab_action(self, name: str) -> bool:
        """Надіслане відео ще не грало: кнопка йде клавішею в його вкладку (див. TAB_ACTIONS). False — як завжди."""
        tab_key = getattr(self.backend, "tab_key", None)
        playing = getattr(self.backend, "media_playing", None)
        if not tab_key or not playing:
            return False
        try:
            if playing():
                # щось уже грає: найчастіше саме надіслане відео (заграло пізніше або ввімкнули на ПК) — воно
                # й отримало медіакнопки, тож далі як завжди
                self._shared_until = 0.0
                return False
            tab_key(TAB_ACTIONS[name])
        except ControlError as e:  # немає віртуальної клавіатури тощо
            log("Не вдалося натиснути клавішу в новій вкладці:", e)
            self._shared_until = 0.0
            return False
        if TAB_ACTIONS[name] == "yt_play":
            threading.Thread(target=self._watch_shared, name="shared-video", daemon=True).start()
        return True

    def _watch_shared(self) -> None:
        """Після K у новій вкладці: заграло — браузер віддав медіакнопки йому, клавіші більше не потрібні."""
        end = time.monotonic() + 3
        while time.monotonic() < end and self._shared_until:
            time.sleep(0.3)
            try:
                if self.backend.media_playing():
                    self._shared_until = 0.0
                    log("Надіслане відео грає: медіакнопки тепер керують ним")
                    return
            except ControlError:
                return

    def post(self, path: str, data: dict) -> dict:
        try:
            if path == "/api/action":
                name = data.get("action")
                if name not in ACTIONS:
                    raise ControlError("Невідома дія")
                times = max(1, min(int(data.get("times") or 1), 10))
                if name in TAB_ACTIONS and time.monotonic() < self._shared_until and self._tab_action(name):
                    return {}
                self.backend.action(name, times)
                if name == "screen_on":
                    self.brightness.power_restore()
                return {}
            if path == "/api/monitor_power":
                self.brightness.power(int(data["display"]), bool(data.get("on")))
                return {}
            if path == "/api/brightness":
                value = max(0, min(int(data["value"]), 100))
                display = data.get("display")
                self.brightness.set(None if display is None else int(display), value)
                return {}
            if path == "/api/open":  # «Поділитися» на телефоні → нова вкладка в браузері на ПК
                url = shared_url(data.get("url"))
                try:
                    self.backend.action("screen_on")  # хочуть дивитись — екран має світити
                except ControlError as e:
                    log("Не вдалося ввімкнути екран:", e)
                return {"url": url, **self._open(url, wait=data.get("wait") is not False)}
            if path == "/api/volume":  # крутилка й жести гучності на телефоні: одразу потрібне значення
                level, muted = data.get("level"), data.get("muted")
                if level is None and muted is None:
                    raise BadRequest("level")
                if muted is not None and not isinstance(muted, bool):
                    raise BadRequest("muted")
                set_volume = getattr(self.backend, "set_volume", None)
                if not set_volume:
                    raise ControlError("Тут гучність змінюється лише кнопками")
                set_volume(None if level is None else max(0, min(int(level), 100)), muted)
                return {"volume": self.volume()}
            if path == "/api/pointer":  # тачпад на телефоні: рух, кнопки, прокрутка — пачкою, по черзі
                pointer = getattr(self.backend, "pointer", None)
                if not pointer:
                    raise ControlError("Тачпад для цього ПК не підтримується")
                pointer(pointer_ops(data))
                return {}
            if path == "/api/keys":  # клавіатура на телефоні: текст і клавіші
                keys = getattr(self.backend, "keys", None)
                if not keys:
                    raise ControlError("Клавіатура для цього ПК не підтримується")
                return {"missing": keys(key_ops(data)) or ""}
            if path == "/api/sleep_timer":
                self.sleep.start(max(0, min(int(data.get("minutes") or 0), 600)))
                return {"sleep_in": self.sleep.remaining()}
            if path == "/api/update":
                return self.update(data.get("action"))
            if path == "/api/lamp":
                return {"lamp": self.lamps.control(str(data.get("id") or ""), data)}
            if path == "/api/lamp/setup":
                return self.lamps.setup(data)
            if path == "/api/quit":
                threading.Thread(target=self.stop, daemon=True).start()
                return {}
            if path == "/api/autostart":  # кнопка «Увімкнути автозапуск» на телефоні
                if data.get("on") is not True:
                    raise BadRequest("Вимкнути автозапуск можна лише на самому ПК")
                if self.backend.demo:
                    raise ControlError("У демо-режимі автозапуск не змінюється")
                enable_autostart()
                log("Автозапуск увімкнено з телефона")
                return {"autostart": autostart_state()}
        except LampError as e:
            raise ControlError(str(e)) from e
        except (KeyError, TypeError, ValueError) as e:
            raise BadRequest(str(e)) from e
        raise NotFound(path)


# ---------------------------------------------------------------- HTTP

class Server(ThreadingHTTPServer):
    daemon_threads = True
    # На Windows SO_REUSEADDR дозволив би двом копіям слухати один порт — вимикаємо.
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)  # без повільного getfqdn() з HTTPServer
        self.server_name, self.server_port = self.server_address[:2]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PCRemote/1.0"
    # З'єднання з телефоном живе довго (keep-alive), а відповідь іде двома шматками (заголовки й тіло).
    # З алгоритмом Нейгла другий шматок чекав, поки телефон підтвердить перший, а телефон підтверджує
    # із затримкою (~40 мс): так кожне натискання запізнювалося на 40 мс.
    disable_nagle_algorithm = True
    app: App

    def log_message(self, format, *args) -> None:  # noqa: A002  кожен запит не логуємо
        pass

    def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store", extra: dict | None = None) -> None:
        self.send_response(code)
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        if self.path.startswith("/api/"):
            # пульт, відкритий з одного ПК, керує й іншими: доступ дає ключ у заголовку, не cookies.
            # Решта сторінок (зокрема /connect з ключем) іншим сайтам недоступна.
            self.send_header("Access-Control-Allow-Origin", "*")
        else:
            self.send_header("X-Frame-Options", "DENY")
        self._headers_buffer.append(b"\r\n")  # заголовки й тіло — одним записом
        if self.command != "HEAD":
            self._headers_buffer.append(body)
        self.flush_headers()

    def _json(self, code: int, obj: dict) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _authorized(self, query: dict) -> bool:
        given = self.headers.get("X-Key") or (query.get("k") or [""])[0]
        ok = hmac.compare_digest(given.encode("utf-8"), self.app.key.encode("utf-8"))
        if ok and not self._is_local():
            self.app.on_remote()
        return ok

    def _old_app(self) -> bool:
        """Запит зі старого застосунку для Android (до 2.8): Java-запити без позначки X-Pult-App."""
        return (self.headers.get("User-Agent") or "").startswith("Dalvik/") and not self.headers.get("X-Pult-App")

    def _is_local(self) -> bool:
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _local_page(self) -> bool:
        """Сторінки лише для самого ПК. Перевірка Host не дає чужому сайту дістатися до них
        через підміну DNS (DNS rebinding)."""
        port = self.server.server_address[1]
        host = (self.headers.get("Host") or "").strip().lower()
        return self._is_local() and host in (f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}")

    def do_OPTIONS(self) -> None:  # noqa: N802  попередній запит браузера (CORS)
        if not self.path.startswith("/api/"):
            return self._json(404, {"ok": False, "error": "Не знайдено"})
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "X-Key, Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        if self.headers.get("Access-Control-Request-Private-Network"):
            self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path in STATIC:
            name, ctype = STATIC[url.path]
            try:
                body = (WEB / name).read_bytes()
            except OSError:
                return self._json(404, {"ok": False, "error": "Файл не знайдено"})
            cache = "max-age=86400" if name.startswith("icon") else "no-cache"
            return self._send(200, body, ctype, cache)
        if url.path in ("/connect", "/connect/status"):
            if not self._local_page():
                return self._json(403, {"ok": False, "error": "Ця сторінка відкривається лише на самому ПК"})
            if url.path == "/connect/status":
                return self._json(200, {"ok": True, "now": time.time(), "phone_seen": self.app.phone_seen,
                                        "network": self.app.network.get(), "update": self.app.updater.info()})
            return self._send(200, connect_page(self.app).encode("utf-8"), "text/html; charset=utf-8")
        if url.path == "/api/hello":
            return self._json(200, {"ok": True, **self.app.hello()})
        if url.path.startswith("/api/"):
            if not self._authorized(query):
                return self._json(401, UNAUTHORIZED)
            if url.path == "/api/ping":  # швидка перевірка ключа: телефон додає ПК саме нею
                return self._json(200, {"ok": True, **self.app.hello(), "sleep_in": self.app.sleep.remaining()})
            if url.path == "/api/state":
                return self._json(200, self.app.state(old_app=self._old_app()))
            if url.path == "/api/volume":
                return self._json(200, {"ok": True, "volume": self.app.volume()})
            if url.path == "/api/peers":
                return self._json(200, {"ok": True, "peers": self.app.discovery.scan()})
            if url.path == "/api/update":
                return self._json(200, {"ok": True, **self.app.updater.info()})
            if url.path == "/api/lamp":
                return self._json(200, {"ok": True, "lamps": self.app.lamps.states(wait=2.5)})
            if url.path == "/api/page":
                return self._page()
        if url.path == "/pult.apk":
            return self._apk(query)
        self._json(404, {"ok": False, "error": "Не знайдено"})

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= 4096:
            self.close_connection = True
            return self._json(413, {"ok": False, "error": "Завеликий запит"})
        raw = self.rfile.read(length) if length else b""
        if url.path == "/connect/open":
            return self._open_settings(raw)
        if url.path == "/connect/update":
            return self._local_update(raw)
        if url.path == "/api/show_qr":  # без ключа: див. App.show_qr
            try:
                self.app.show_qr()
            except ControlError as e:
                return self._json(409, {"ok": False, "error": str(e)})
            return self._json(200, {"ok": True, **self.app.hello()})
        if not self._authorized(parse_qs(url.query)):
            return self._json(401, UNAUTHORIZED)
        if url.path == "/api/quit" and not self._is_local():
            return self._json(403, {"ok": False, "error": "Зупинити пульт можна лише з самого ПК"})
        try:
            data = json.loads(raw or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self._json(400, {"ok": False, "error": "Некоректний запит"})
        try:
            result = self.app.post(url.path, data)
        except ControlError as e:
            return self._json(409, {"ok": False, "error": str(e)})
        except BadRequest:
            return self._json(400, {"ok": False, "error": "Некоректні дані"})
        except NotFound:
            return self._json(404, {"ok": False, "error": "Не знайдено"})
        except Exception as e:  # noqa: BLE001
            log("Помилка:", repr(e))
            return self._json(500, {"ok": False, "error": f"Помилка на ПК: {e}"})
        self._json(200, {"ok": True, **result})


    def _page(self) -> None:
        """Сторінка пульта для застосунку на Android разом із підписом (див. page_signature)."""
        sig = page_signature()
        try:
            body = (WEB / "index.html").read_bytes() if sig else None
        except OSError:
            body = None
        if body is None:
            return self._json(404, {"ok": False, "error": "Сторінки для застосунку в цій версії пульта немає"})
        self._send(200, body, "text/html; charset=utf-8",
                   extra={"X-Pult-Page": str(sig["code"]), "X-Pult-Sig": sig["sig"]})

    def _apk(self, query: dict) -> None:
        """Застосунок для Android з уже вшитими адресою й ключем цього ПК: після встановлення
        він одразу керує цим ПК, QR-код удруге сканувати не треба. Віддаємо лише тому, хто знає ключ."""
        if not self._authorized(query):
            return self._json(401, UNAUTHORIZED)
        try:
            apk = APK.read_bytes()
        except OSError:
            return self._json(404, {"ok": False, "error": "Застосунку для Android у цій версії пульта немає"})
        host = (self.headers.get("Host") or "").strip()
        if not HOST_RE.match(host):  # адреса, за якою телефон бачить цей ПК
            host = f"{lan_ips()[0]}:{self.app.port}"
        pc = {"id": self.app.id, "key": self.app.key, "base": f"http://{host}", "name": self.app.name,
              "os": self.app.backend.os_id}
        try:
            import apkpatch

            body = apkpatch.inject(apk, json.dumps([pc], ensure_ascii=False).encode("utf-8"))
        except (ImportError, ValueError) as e:
            log("Не вдалося підготувати застосунок:", e)
            return self._json(500, {"ok": False, "error": "Не вдалося підготувати застосунок"})
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.android.package-archive")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition",
                         "attachment; filename=\"PultPC.apk\"; filename*=UTF-8''%D0%9F%D1%83%D0%BB%D1%8C%D1%82%20%D0%9F%D0%9A.apk")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _local_update(self, raw: bytes) -> None:
        """Кнопки оновлення на сторінці з QR-кодом (Пуск → «Пульт ПК»)."""
        if not self._local_page() or self.headers.get("X-Pult") != "1":
            return self._json(403, {"ok": False, "error": "Лише зі сторінки на самому ПК"})
        try:
            action = json.loads(raw or b"{}").get("action")
        except (ValueError, AttributeError):
            action = None
        try:
            return self._json(200, {"ok": True, **self.app.update(action)})
        except ControlError as e:
            return self._json(409, {"ok": False, "error": str(e)})
        except BadRequest:
            return self._json(400, {"ok": False, "error": "Некоректний запит"})

    def _open_settings(self, raw: bytes) -> None:
        """Кнопки на сторінці з QR-кодом: відкрити налаштування мережі чи дозволити пульт у брандмауері.
        Заголовок X-Pult звичайна HTML-форма чужого сайту надіслати не може."""
        if not self._local_page() or self.headers.get("X-Pult") != "1":
            return self._json(403, {"ok": False, "error": "Лише зі сторінки на самому ПК"})
        if os.name != "nt":
            return self._json(409, {"ok": False, "error": "Лише для Windows"})
        try:
            what = json.loads(raw or b"{}").get("what")
        except (ValueError, AttributeError):
            what = None
        try:
            import winsetup

            if what == "network":
                winsetup.open_network_settings()
            elif what == "firewall":
                if not winsetup.fix_firewall(sys.executable):
                    return self._json(409, {"ok": False, "error": "Windows не дав змінити налаштування брандмауера"})
            else:
                return self._json(400, {"ok": False, "error": "Некоректний запит"})
        except OSError as e:
            return self._json(500, {"ok": False, "error": f"Не вдалося: {e}"})
        self._json(200, {"ok": True})


def qr_svg(data: str) -> str | None:
    try:
        import qrcode
        import qrcode.image.svg
    except ImportError:
        return None
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
    svg = img.to_string(encoding="unicode")
    return svg[svg.find("<svg"):]  # без XML-заголовка


def page_mode() -> tuple[bool, bool]:
    """(Windows?, встановлена збірка «Пульт ПК.exe»?) — від цього залежать підказки на сторінці."""
    if os.name != "nt":
        return False, False
    try:
        import winsetup

        return True, winsetup.is_installed()
    except Exception:  # noqa: BLE001
        return True, False


def connect_page(app: App) -> str:
    urls = app.urls()
    svgs = [qr_svg(u) for u in urls]
    qr_block = (
        '<div class="qr">' + "".join(f'<div data-qr="{i}"{" hidden" if i else ""}>{svg}</div>'
                                     for i, svg in enumerate(svgs)) + '</div>' if svgs[0]
        else '<p class="warn">QR-код не намалювався: не встановлено пакет qrcode. '
             'Набери на телефоні посилання, що нижче, вручну.</p>'
    )
    windows, installed = page_mode()
    if len(urls) > 1 and svgs[0]:
        addresses = ("Адреси цього ПК (натисни іншу, і QR-код зміниться):<br>"
                     + "".join(f'<button type="button" class="addr{" on" if not i else ""}" data-pick="{i}">'
                               f'{escape(urlparse(u).hostname)}</button>' for i, u in enumerate(urls)))
    else:
        hosts = ", ".join(f"<b>{escape(urlparse(u).hostname)}</b>" for u in urls)
        addresses = f"Адреса в QR-коді: {hosts}" if svgs[0] else f"Адреси цього ПК: {hosts}"
    links = "".join(f'<code data-link="{i}"{" hidden" if i and svgs[0] else ""}>{escape(u)}</code>'
                    for i, u in enumerate(urls))
    firewall = (
        '<li>Брандмауер Windows міг заблокувати пульт. '
        '<button type="button" data-open="firewall">Дозволити пульт у брандмауері</button> '
        '<span class="muted block">Windows спитає, чи дозволити зміни: натисни «Так».</span></li>'
        if windows else
        '<li>Якщо ввімкнено брандмауер (ufw, firewalld), дозволь TCP і UDP порт '
        f'{app.port}.</li>'
    )
    if installed:
        foot = ("<p>Пульт працює у фоні й сам запускається разом з Windows: більше нічого вмикати не треба. "
                "Поки телефоном користуються, комп'ютер не засинає.</p>"
                "<p>Показати цей код ще раз: <b>Пуск → «Пульт ПК»</b>. "
                "Видалити: <b>Параметри → Програми → «Пульт ПК»</b>.</p>")
        stopped = "Пульт зупинився. Запусти його знову: Пуск → «Пульт ПК»."
    else:
        foot = "<p>Уже маєш пульт для іншого ПК? Однаково відскануй: цей ПК з'явиться в перемикачі.</p>"
        stopped = "Пульт зупинився. Запусти його знову, і ця сторінка оновиться."
    demo = '<p class="warn">Демо-режим: натискання лише показуються в консолі.</p>' if app.backend.demo else ""
    js = json.dumps({"opened": time.time(), "stopped": stopped, "version": VERSION},
                    ensure_ascii=False).replace("</", "<\\/")
    return f"""<!DOCTYPE html>
<html lang="uk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Пульт ПК — підключи телефон</title><link rel="icon" href="icon.svg">
<style>
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0e1014;color:#eef0f5;
font:16px/1.5 system-ui,"Segoe UI",sans-serif}}
main{{width:100%;max-width:620px;padding:28px 22px 40px;text-align:center}}
h1{{font-size:28px;margin:0}} h1 span{{color:#4ade80}}
.sub{{color:#a3a9b8;margin:4px 0 0}}
.card{{display:flex;gap:26px;align-items:center;background:#171a21;border:1px solid #262b36;border-radius:22px;
padding:22px;margin:22px 0 16px;text-align:left}}
.qr{{flex:none;background:#fff;border-radius:16px;padding:10px;width:250px;height:250px}}
.qr>div,.qr svg{{width:100%;height:100%;display:block}}
.steps{{margin:0;padding-left:22px;color:#cfd3dc}} .steps li{{margin:0 0 12px}} .steps b{{color:#fff}}
.status{{display:inline-flex;align-items:center;gap:10px;padding:10px 18px;border-radius:999px;font-weight:600;
background:#2a2412;color:#ffcf6b}}
.status .dot{{width:10px;height:10px;border-radius:50%;background:currentColor;animation:pulse 1.4s infinite}}
.status.ok{{background:#12291b;color:#4ade80}} .status.ok .dot{{animation:none}}
.status.bad{{background:#2c1517;color:#ff8a8a}} .status.bad .dot{{animation:none}}
@keyframes pulse{{50%{{opacity:.25}}}}
.alert{{background:#2c1f10;border:1px solid #6b4a17;color:#ffdca3;border-radius:16px;padding:14px 16px;margin:16px 0 0;
text-align:left}}
.alert b{{color:#fff}}
.upd{{background:#132235;border:1px solid #2b4a70;color:#cfe2ff;border-radius:16px;padding:14px 16px;margin:16px 0 0;
text-align:left}}
.upd b{{color:#fff}} .upd ul{{margin:8px 0 4px;padding-left:20px}} .upd p{{margin:8px 0 0}} .upd .err{{color:#ff9b9b}}
button.link{{background:none;color:#ffb547;padding:0;margin:0 0 0 4px;font-weight:600;text-decoration:underline}}
details{{margin:18px 0 0;text-align:left;background:#171a21;border:1px solid #262b36;border-radius:16px;padding:12px 16px}}
summary{{cursor:pointer;font-weight:600}} details ul{{margin:10px 0 2px;padding-left:20px;color:#cfd3dc}}
details li{{margin:8px 0}}
button{{font:inherit;font-weight:600;color:#0e1014;background:#ffb547;border:0;border-radius:10px;padding:7px 14px;
margin:6px 0;cursor:pointer}}
button:disabled{{opacity:.6;cursor:default}}
code{{display:inline-block;background:#0e1014;padding:4px 8px;border-radius:8px;color:#ffb547;word-break:break-all;
margin:4px 6px 0 0}}
.muted,.foot{{color:#8b92a3;font-size:14px}} .block{{display:block}} .foot{{margin-top:22px}} .foot p{{margin:6px 0}} .foot b{{color:#cfd3dc}}
.warn{{color:#ffb547}} [hidden]{{display:none!important}}
button.addr{{background:#0e1014;color:#ffb547;font-family:ui-monospace,monospace;font-weight:500;margin:4px 6px 0 0}}
button.addr.on{{background:#ffb547;color:#0e1014}}
@media (max-width:560px){{.card{{flex-direction:column;text-align:left}}}}
</style></head><body><main>
<h1>Пульт ПК працює <span>✓</span></h1>
<p class="sub">Комп'ютер «{escape(app.name)}»</p>
{demo}
<div class="card">
{qr_block}
<ol class="steps">
<li>Відкрий <b>камеру</b> на телефоні й наведи на цей код.</li>
<li>Натисни на <b>посилання</b>, що з'явиться. Відкриється пульт.</li>
<li>Щоб наступного разу відкривати пульт одним дотиком: у меню браузера «<b>Додати на головний екран</b>».
На Android пульт ще й запропонує <b>застосунок</b>: з ним звуком ПК можна керувати кнопками гучності телефона.</li>
</ol>
</div>
<div id="status" class="status"><span class="dot"></span><span id="statusText">Чекаю на телефон…</span></div>
<div id="net" class="alert" hidden>
<b>Телефон не зможе підключитися:</b> мережу «<span id="netName"></span>» у Windows позначено як
«Загальнодоступна». У такій мережі Windows не пускає інші пристрої до комп'ютера.<br>
<button type="button" data-open="network">Відкрити налаштування мережі</button><br>
Там натисни «Властивості» біля своєї мережі й обери «<b>Приватна мережа</b>». Це безпечно для домашнього Wi-Fi.
</div>
<div id="upd" class="upd" hidden></div>
<details id="help"><summary>Телефон не підключається?</summary><ul>
<li>Телефон має бути в <b>тій самій Wi-Fi мережі</b>, що й комп'ютер: не мобільний інтернет і не гостьова мережа.</li>
<li>Вимкни VPN на телефоні, якщо він є. Якщо VPN увімкнено на ПК, дозволь у ньому локальну мережу (LAN)
або вимкни його на час підключення.</li>
<li>{addresses}<span class="muted block">Телефон довго відкриває посилання, а тоді пише про час очікування? Значить, він
не бачить ПК за цією адресою: спробуй іншу або перевір, чи телефон у тій самій мережі.</span></li>
{firewall}
<li>Або набери посилання в браузері телефону вручну:<br>{links}</li>
</ul><p id="openMsg" class="muted" hidden></p></details>
<div class="foot">{foot}
<p>Версія {VERSION} · <button type="button" class="link" data-upd="check">Перевірити оновлення</button>
<span id="updMsg"></span></p></div>
</main>
<script>
const P = {js};
const $ = id => document.getElementById(id);
function setStatus(cls, text) {{ $('status').className = 'status ' + cls; $('statusText').textContent = text; }}
let updating = false;
function el(tag, text, cls) {{
  const e = document.createElement(tag);
  if (text) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}}
function notesList(text) {{
  const ul = el('ul');
  text.split('\\n').map(s => s.replace(/^[-*•]\\s*/, '').trim()).filter(Boolean).slice(0, 8)
    .forEach(s => ul.append(el('li', s)));
  return ul;
}}
function renderUpdate(u) {{
  const box = $('upd');
  if (!u) {{ box.hidden = true; return; }}
  if (u.version !== P.version) {{ location.reload(); return; }}  // пульт уже оновився
  const busy = ['downloading', 'installing', 'restarting'].includes(u.state);
  updating = busy;
  const items = [];
  if (u.state === 'downloading') items.push(el('b', `Завантажую нову версію ${{u.latest}}… ${{u.progress || 0}}%`));
  else if (busy) items.push(el('b', `Встановлюю нову версію ${{u.latest}}…`),
    el('p', 'Пульт на хвилинку зупиниться, а ця сторінка оновиться сама.'));
  else if (u.available) {{
    items.push(el('b', `Вийшла нова версія пульта: ${{u.latest}} (зараз ${{u.version}})`));
    if (u.notes) items.push(notesList(u.notes));
    if (u.state === 'error' && u.error) items.push(el('p', u.error, 'err'));
    if (u.can_install) {{
      const b = el('button', u.state === 'error' ? 'Спробувати ще раз' : 'Оновити');
      b.type = 'button';
      b.dataset.upd = 'install';
      items.push(b);
    }} else if (u.manual) items.push(el('p', u.manual));
  }}
  box.replaceChildren(...items);
  box.hidden = !items.length;
}}
async function updateAction(b) {{
  b.disabled = true;
  const msg = $('updMsg');
  msg.textContent = b.dataset.upd === 'check' ? 'Перевіряю…' : '';
  try {{
    const r = await fetch('/connect/update', {{method: 'POST', headers: {{'X-Pult': '1', 'Content-Type': 'application/json'}},
      body: JSON.stringify({{action: b.dataset.upd}})}});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error);
    msg.textContent = b.dataset.upd === 'check' && !d.available ? 'Це остання версія ✓' : '';
    renderUpdate(d);
  }} catch (e) {{
    msg.textContent = e.message || 'Не вдалося.';
  }}
  b.disabled = false;
}}
async function poll() {{
  try {{
    const d = await (await fetch('/connect/status', {{cache: 'no-store'}})).json();
    if (d.phone_seen && d.phone_seen > P.opened - 60) setStatus('ok', 'Телефон підключено ✓ Цю сторінку можна закрити.');
    else setStatus('', 'Чекаю на телефон…');
    const net = d.network;
    $('net').hidden = !(net && net.public);
    if (net && net.public) $('netName').textContent = net.name;
    renderUpdate(d.update);
  }} catch (e) {{
    if (updating) setStatus('', 'Оновлюю пульт… Сторінка оновиться сама.');
    else setStatus('bad', P.stopped);
  }}
}}
function pick(i) {{
  for (const e of document.querySelectorAll('[data-qr],[data-link]')) e.hidden = (e.dataset.qr ?? e.dataset.link) !== i;
  for (const e of document.querySelectorAll('button[data-pick]')) e.classList.toggle('on', e.dataset.pick === i);
}}
document.addEventListener('click', async ev => {{
  const a = ev.target.closest('button[data-pick]');
  if (a) return pick(a.dataset.pick);
  const u = ev.target.closest('button[data-upd]');
  if (u) return updateAction(u);
  const b = ev.target.closest('button[data-open]');
  if (!b) return;
  b.disabled = true;
  const msg = $('openMsg');
  try {{
    const r = await fetch('/connect/open', {{method: 'POST', headers: {{'X-Pult': '1', 'Content-Type': 'application/json'}},
      body: JSON.stringify({{what: b.dataset.open}})}});
    const d = await r.json();
    if (!d.ok) throw new Error(d.error);
    if (b.dataset.open === 'firewall') {{
      msg.hidden = false;
      msg.textContent = 'Готово. Тепер знову відскануй QR-код телефоном.';
    }}
  }} catch (e) {{
    msg.hidden = false;
    msg.textContent = e.message || 'Не вдалося.';
    $('help').open = true;
  }}
  setTimeout(() => {{ b.disabled = false; }}, 1500);
}});
poll();
setInterval(poll, 2000);
</script>
</body></html>"""


# ---------------------------------------------------------------- автозапуск і зупинка

def _call_local(port: int, key: str, path: str) -> bool:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=b"{}", method="POST",
        headers={"X-Key": key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=3) as r:
            return r.status == 200
    except OSError:
        return False


def _port_busy(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


SYSTEMD_UNIT = """[Unit]
Description=Пульт ПК (керування з телефону)
After=network-online.target

[Service]
ExecStart="{python}" "{script}"
WorkingDirectory={here}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""


def set_autostart_linux(enable: bool, cfg: dict) -> int:
    """Служба systemd користувача: стартує після входу в систему, без вікон."""
    unit_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user"
    unit = unit_dir / "pc-remote.service"
    ctl = ["systemctl", "--user"]
    if not enable:
        subprocess.run([*ctl, "disable", "--now", "pc-remote.service"], check=False)
        unit.unlink(missing_ok=True)
        subprocess.run([*ctl, "daemon-reload"], check=False)
        print("Автозапуск вимкнено, фоновий пульт зупинено.")
        return 0
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit.write_text(SYSTEMD_UNIT.format(python=sys.executable, script=HERE / "server.py", here=HERE), "utf-8")
    subprocess.run([*ctl, "daemon-reload"], check=True)
    if _port_busy(cfg["port"]):
        subprocess.run([*ctl, "enable", "pc-remote.service"], check=True)
        print("Готово: пульт запускатиметься після входу в систему.\n"
              "Зараз він уже працює в іншому вікні; фонова служба стартує після наступного входу "
              "(або закрий те вікно й виконай: systemctl --user start pc-remote).")
    else:
        subprocess.run([*ctl, "enable", "--now", "pc-remote.service"], check=True)
        print("Готово: пульт уже працює у фоні й запускатиметься після кожного входу в систему.\n"
              "Стан: systemctl --user status pc-remote · лог: journalctl --user -u pc-remote")
    return 0


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "PC Remote"


def set_autostart_windows(enable: bool, cfg: dict) -> int:
    """Запис у реєстрі «Run»: Windows запускає підписаний pythonw.exe без жодних скриптів,
    тож «Інтелектуальне керування програмами» не заважає. Видно в Диспетчері завдань → «Автозавантаження»."""
    import winreg

    # ярлик з попередньої версії пульта, якщо був
    (Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
     / "Пульт ПК.lnk").unlink(missing_ok=True)

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if not enable:
            try:
                winreg.DeleteValue(key, RUN_NAME)
            except FileNotFoundError:
                pass
            stopped = _call_local(cfg["port"], cfg["key"], "/api/quit")
            print("Автозапуск вимкнено." + (" Фоновий пульт зупинено." if stopped else ""))
            return 0
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        if not pythonw.exists():
            pythonw = Path(sys.executable)
        script = HERE / "server.py"
        winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, f'"{pythonw}" "{script}"')
    print("Готово: пульт запускатиметься разом з Windows, у фоні.")

    if _port_busy(cfg["port"]):
        print("Пульт уже працює (мабуть, у вікні start.py). Після перезавантаження ПК він запуститься сам у фоні.")
    else:
        subprocess.Popen([str(pythonw), str(script)], cwd=str(HERE), creationflags=0x00000008)  # DETACHED_PROCESS
        print("Фоновий пульт запущено. Якщо Windows спитає про брандмауер — дозволь «Приватні мережі».")
    return 0


# ---------------------------------------------------------------- автозапуск: чи стоїть

STARTUP_APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"


def _unit_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / "pc-remote.service"


def _windows_run_command() -> str:
    """Що стоїть у «Run», щоб разом з Windows запускався саме цей пульт (як у winsetup.register)."""
    exe = Path(sys.executable)
    if not bundled():
        pythonw = exe.with_name("pythonw.exe")
        exe = pythonw if pythonw.exists() else exe
    script = HERE / "server.py"
    return f'"{exe}" "{script}"'


def _run_points_here(value: str) -> bool:
    parts = re.findall(r'"([^"]+)"', value or "")
    if len(parts) < 2 or not Path(parts[0]).exists():
        return False
    return os.path.normcase(os.path.normpath(parts[-1])) == os.path.normcase(str(HERE / "server.py"))


def autostart_state() -> bool | None:
    """Чи запуститься цей пульт сам після входу в систему. None — не знаємо (інша ОС, немає доступу)."""
    try:
        if sys.platform.startswith("linux"):
            unit = _unit_path()
            enabled = unit.parent / "default.target.wants" / unit.name
            # служба з попередньої папки пульта (архів розпакували деінде) запускала б не цей пульт
            return enabled.exists() and str(HERE / "server.py") in unit.read_text("utf-8")
        if os.name == "nt":
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                value, _ = winreg.QueryValueEx(key, RUN_NAME)
            if not _run_points_here(str(value)):
                return False
            try:  # вимкнено в Диспетчері завдань → «Автозавантаження»: непарний перший байт
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_APPROVED) as key:
                    flag, _ = winreg.QueryValueEx(key, RUN_NAME)
                if isinstance(flag, bytes) and flag[:1] and flag[0] & 1:
                    return False
            except OSError:
                pass
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return None


def enable_autostart() -> None:
    """Запускати цей пульт після входу в систему. Він уже працює, тож нічого не запускаємо — лише записуємо."""
    if sys.platform.startswith("linux"):
        unit = _unit_path()
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text(SYSTEMD_UNIT.format(python=sys.executable, script=HERE / "server.py", here=HERE), "utf-8")
        for args in (["daemon-reload"], ["enable", unit.name]):
            try:
                r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.SubprocessError) as e:
                raise ControlError(f"Не вдалося ввімкнути автозапуск: {e}") from e
            if r.returncode:
                detail = (r.stderr or r.stdout).strip().splitlines()
                raise ControlError("Не вдалося ввімкнути автозапуск: " + (detail[-1] if detail else f"код {r.returncode}"))
        return
    if os.name == "nt":
        import winreg

        try:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, _windows_run_command())
        except OSError as e:
            raise ControlError(f"Не вдалося ввімкнути автозапуск: {e}") from e
        try:  # якщо вимкнули в Диспетчері завдань — увімкнути там само
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_APPROVED, 0,
                                winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
                flag, _ = winreg.QueryValueEx(key, RUN_NAME)
                if isinstance(flag, bytes) and flag[:1] and flag[0] & 1:
                    winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_BINARY, bytes([2]) + bytes(11))
        except OSError:
            pass
        return
    raise ControlError("Автозапуск налаштовується лише на Windows і Linux")


def bundled() -> bool:
    """Запущено зі збірки «Пульт ПК.exe» (Windows, без встановленого Python)."""
    if os.name != "nt":
        return False
    try:
        import winsetup

        return winsetup.is_bundle()
    except Exception:  # noqa: BLE001
        return False


def set_autostart(enable: bool, cfg: dict) -> int:
    if sys.platform.startswith("linux"):
        return set_autostart_linux(enable, cfg)
    if os.name == "nt":
        return set_autostart_windows(enable, cfg)
    log("Автозапуск налаштовується лише на Windows і Linux.")
    return 1


# ---------------------------------------------------------------- запуск

def main() -> int:
    ap = argparse.ArgumentParser(description="Пульт ПК: керування з телефону")
    ap.add_argument("--port", type=int, help=f"порт (типово {DEFAULT_PORT})")
    ap.add_argument("--qr", action="store_true", help="відкрити на ПК сторінку з QR-кодом")
    ap.add_argument("--demo", action="store_true", help="нічого не керувати, лише показувати натискання")
    ap.add_argument("--name", help="назва цього ПК у перемикачі на телефоні")
    ap.add_argument("--autostart", choices=["on", "off"], help="запуск разом із системою")
    ap.add_argument("--stop", action="store_true", help="зупинити пульт, що працює у фоні")
    ap.add_argument("--new-key", action="store_true", help="створити новий ключ доступу")
    ap.add_argument("--uninstall", action="store_true", help="видалити пульт (автозапуск, ярлики, збірку)")
    ap.add_argument("--quiet", action="store_true", help=argparse.SUPPRESS)  # видалення без запитань
    ap.add_argument("--install-update", action="store_true", help=argparse.SUPPRESS)  # див. updater.py
    ap.add_argument("--config", help=argparse.SUPPRESS)  # інший файл налаштувань (для перевірок)
    args = ap.parse_args()

    if args.install_update and os.name == "nt":
        import winsetup

        return winsetup.install_update()
    if args.uninstall:
        if os.name == "nt":
            import winsetup

            return winsetup.uninstall(quiet=args.quiet)
        cfg, _ = load_config()
        return set_autostart(False, cfg)

    if args.config:
        global CONFIG_PATH
        CONFIG_PATH = Path(args.config).resolve()
    cfg, first_run = load_config(new_key=args.new_key, name=args.name)
    port = args.port or cfg["port"]
    if args.autostart:
        return set_autostart(args.autostart == "on", cfg)
    if args.stop:
        ok = _call_local(port, cfg["key"], "/api/quit")
        print("Пульт зупинено." if ok else "Пульт не запущено.")
        return 0

    backend = make_backend(demo=args.demo)
    app = App(backend, cfg, port)
    try:
        httpd = Server(("0.0.0.0", port), type("BoundHandler", (Handler,), {"app": app}))
    except OSError as e:
        log(f"Порт {port} зайнятий: пульт уже запущено або цей порт використовує інша програма ({e}).")
        if args.qr:
            webbrowser.open(f"http://127.0.0.1:{port}/connect")
        return 1
    app.stop = httpd.shutdown
    app.discovery.start()
    app.brightness.prefetch()
    app.updater.start()

    connect_url = f"http://127.0.0.1:{port}/connect"
    log(f"Пульт ПК {VERSION} «{app.name}» запущено (режим: {backend.name}).")
    for note in backend.warnings():
        log("Увага:", note)
    log(f"Посилання для телефону: {app.urls()[0]}")
    log(f"QR-код для телефону:    {connect_url}")
    log("Щоб зупинити, закрий це вікно або натисни Ctrl+C.")
    if args.qr or (first_run and os.name == "nt" and not bundled()):
        webbrowser.open(connect_url)  # збірка «Пульт ПК.exe» відкриває цю сторінку сама
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    httpd.server_close()
    if app.restart_requested and sys.executable:
        log(f"Перезапускаю пульт: {sys.executable} {' '.join(sys.argv)}")
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable, *sys.argv])  # той самий процес, уже з новими файлами
    log("Пульт зупинено.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
