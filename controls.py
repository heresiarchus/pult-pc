"""Що саме вміє робити пульт: дії з клавішами, яскравість, сон.

Керування для Windows — у win.py, для Linux (GNOME) — у linux.py.
З ключем --demo (або на іншій системі) працює демо-режим: натискання лише пишуться в консоль.
"""
from __future__ import annotations

import os
import queue
import re
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

VERSION = "2.13"

# Найстаріший застосунок для Android, з яким працює сторінка пульта цієї версії (web/index.html).
# Нову сторінку застосунок бере у свого ПК сам, без перевстановлення (android/…/PageUpdate.java), тож новий
# APK ставити треба, лише коли змінився сам застосунок (android/, jsqr.js) або сторінці потрібне те, чого
# старіший застосунок не вміє. Тоді підніми APP_NEEDED до VERSION: телефон запропонує оновити застосунок.
APP_NEEDED = "2.11"

# Звідки пульт бере оновлення: розділ Releases цього репозиторію на GitHub (див. updater.py).
UPDATE_REPO = "heresiarchus/pult-pc"


def parse_version(text) -> tuple[int, ...] | None:
    """«2.10.1» → (2, 10, 1); щось інше — None."""
    if not isinstance(text, str) or not re.fullmatch(r"\d{1,4}(\.\d{1,4}){0,3}", text):
        return None
    parts = [int(x) for x in text.split(".")]
    while len(parts) > 1 and parts[-1] == 0:  # 2.2 == 2.2.0
        parts.pop()
    return tuple(parts)


def version_code(text: str = VERSION) -> int:
    """Номер версії застосунку для Android (versionCode): 2.2 → 20200, 2.10.3 → 21003."""
    parts = [int(x) for x in text.split(".")] + [0, 0]
    return parts[0] * 10000 + parts[1] * 100 + parts[2]

# Дії, які приймає сервер від телефону.
ACTIONS = {
    # медіаклавіші: працюють для YouTube навіть у фоновій вкладці
    "media_play_pause", "media_next", "media_prev",
    # системна гучність
    "vol_up", "vol_down", "vol_mute",
    # гарячі клавіші YouTube: потрібна активна вкладка YouTube
    "yt_back", "yt_forward", "yt_play", "yt_fullscreen", "yt_captions", "yt_slower", "yt_faster",
    # екран і сон
    "screen_off", "screen_on", "sleep_now",
}


class ControlError(Exception):
    """Помилка, яку варто показати людині на телефоні."""


def log(*args) -> None:
    if sys.stderr is not None:
        print(time.strftime("%H:%M:%S"), *args, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- тачпад і клавіатура з телефона

MOUSE_BUTTONS = ("left", "right", "middle")
# клавіші, які можна натиснути з телефона (текст набирається окремо, будь-якими літерами)
KEY_NAMES = frozenset([
    "enter", "backspace", "delete", "tab", "esc", "space", "up", "down", "left", "right",
    "home", "end", "pgup", "pgdn", "insert", "minus", "equal",
    *(f"f{i}" for i in range(1, 13)), *"abcdefghijklmnopqrstuvwxyz", *"0123456789",
])
KEY_MODS = ("ctrl", "alt", "shift", "super")
MAX_OPS = 200
MAX_TEXT = 2000


def _num(v, limit: int) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError("число")
    return max(-limit, min(int(round(v)), limit))


def pointer_ops(data: dict) -> list[tuple]:
    """Команди миші з телефона → [("move", dx, dy) | ("scroll", sx, sy) | ("button", кнопка, дія)].
    Прокрутка в 1/120 «клацання» коліщатка: sy > 0 — донизу сторінки, sx > 0 — праворуч."""
    ops = data.get("ops")
    if not isinstance(ops, list) or not ops or len(ops) > MAX_OPS:
        raise ValueError("ops")
    out = []
    for op in ops:
        if not isinstance(op, dict):
            raise ValueError("ops")
        if "move" in op:
            dx, dy = op["move"]
            out.append(("move", _num(dx, 5000), _num(dy, 5000)))
        elif "scroll" in op:
            sx, sy = op["scroll"]
            out.append(("scroll", _num(sx, 12000), _num(sy, 12000)))
        elif "button" in op:
            if op["button"] not in MOUSE_BUTTONS or op.get("do", "click") not in ("click", "double", "down", "up"):
                raise ValueError("button")
            out.append(("button", op["button"], op.get("do", "click")))
        else:
            raise ValueError("ops")
    return out


def key_ops(data: dict) -> list[tuple]:
    """Клавіатура з телефона → [("text", рядок) | ("key", назва, (модифікатори…), скільки разів)]."""
    ops = data.get("ops")
    if not isinstance(ops, list) or not ops or len(ops) > MAX_OPS:
        raise ValueError("ops")
    out, total = [], 0
    for op in ops:
        if not isinstance(op, dict):
            raise ValueError("ops")
        if "text" in op:
            text = op["text"]
            if not isinstance(text, str) or not text:
                raise ValueError("text")
            total += len(text)
            out.append(("text", text.replace("\r\n", "\n").replace("\r", "\n")))
        elif "key" in op:
            mods = op.get("mods") or []
            if op["key"] not in KEY_NAMES or not isinstance(mods, list) or any(m not in KEY_MODS for m in mods):
                raise ValueError("key")
            out.append(("key", op["key"], tuple(m for m in KEY_MODS if m in mods), max(1, min(_num(op.get("times", 1), 100), 100))))
        else:
            raise ValueError("ops")
    if total > MAX_TEXT:
        raise ValueError("text")
    return out


# ---------------------------------------------------------------- посилання з телефона

URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'«»“”]+", re.I)
YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}
YT_ID = re.compile(r"[A-Za-z0-9_-]{11}")
YT_KEEP = ("v", "t", "start", "list", "index")  # решту (si, feature, pp…) YouTube додає для статистики


def shared_url(text) -> str:
    """Посилання, яке телефон надіслав через «Поділитися»: перше http(s)-посилання в тексті
    (застосунки часто додають до нього назву відео). Посилання YouTube — до звичайного вигляду
    для комп'ютера: youtu.be, shorts і мобільна версія → www.youtube.com/watch?v=…"""
    if not isinstance(text, str):
        raise ValueError("url")
    m = URL_IN_TEXT.search(text[:4000])
    if not m:
        raise ControlError("Не бачу посилання. Поділись відео з YouTube або посиланням з браузера.")
    url = m.group(0).rstrip(".,;:!?")
    while url.endswith(")") and url.count(")") > url.count("("):  # «(дивись https://…)»
        url = url[:-1]
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        parts.port  # noqa: B018  кривий порт — ValueError
    except ValueError:
        host = ""
    if not host or len(url) > 2000 or any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise ControlError("Посилання якесь дивне — не відкриваю.")
    return _youtube_url(parts, host) or url


def _youtube_url(parts, host: str) -> str | None:
    query = parse_qs(parts.query)
    path = parts.path.rstrip("/")
    video = None
    if host == "youtu.be":
        video = path.lstrip("/")
    elif host in YT_HOSTS:
        m = re.fullmatch(r"/(?:shorts|live|embed)/([^/]+)", path)
        if m:
            video = m.group(1)
        elif path == "/watch":
            video = (query.get("v") or [""])[0]
        else:  # канал, плейлист, пошук: лише мобільну версію — на звичайну
            if host == "www.youtube.com":
                return None
            return urlunsplit(("https", "www.youtube.com", parts.path, parts.query, parts.fragment))
    if not video or not YT_ID.fullmatch(video):
        return None
    keep = [("v", video)] + [(k, query[k][0]) for k in YT_KEEP if k != "v" and query.get(k)]
    return "https://www.youtube.com/watch?" + urlencode(keep)


SESSION_VARS = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
                "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE")


def session_env() -> dict:
    """Оточення графічного сеансу Linux. Служба systemd --user стартує ще до того, як GNOME
    передасть їй DISPLAY і WAYLAND_DISPLAY, тож беремо їх у systemd на момент запиту."""
    env = dict(os.environ)
    try:
        out = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True,
                             timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return env
    for line in out.splitlines():
        name, sep, value = line.partition("=")
        if sep and name in SESSION_VARS and not env.get(name) and not value.startswith("$'"):
            env[name] = value
    return env


class PowerShellDown(ControlError):
    """Сама PowerShell не запустилась чи не відповідає (а не команда в ній завершилась помилкою)."""


class PowerShell:
    """Одна запущена PowerShell на весь час роботи пульта (Windows). Запуск нової — до секунди,
    а рядок у вже запущеній виконується за десятки мілісекунд: повзунок яскравості екрана
    ноутбука інакше відставав би на секунду. Виконує лише наші власні команди, по рядку."""

    EXE = "powershell"
    MARK = "PULT:"
    LOOP = (
        "$ProgressPreference='SilentlyContinue';[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "while($true){$l=[Console]::In.ReadLine();if($null -eq $l){break};"
        "try{$r=@(Invoke-Expression $l) -join ' ';[Console]::Out.WriteLine('PULT:OK '+$r)}"
        "catch{[Console]::Out.WriteLine('PULT:ERR '+(($_.Exception.Message -split [char]10)[0]))};"
        "[Console]::Out.Flush()}"
    )

    def __init__(self, exe: str | None = None, flags: int = 0) -> None:
        self.exe = exe or self.EXE
        self.flags = flags
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue = queue.Queue()
        self._lock = threading.Lock()

    def _start(self) -> None:
        try:
            proc = subprocess.Popen([self.exe, "-NoProfile", "-NonInteractive", "-Command", self.LOOP],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    creationflags=self.flags)
        except OSError as e:
            raise PowerShellDown(f"PowerShell не запускається: {e}") from e
        lines: queue.Queue = queue.Queue()

        def read() -> None:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith(self.MARK):
                    lines.put(line[len(self.MARK):])
            lines.put(None)

        threading.Thread(target=read, daemon=True, name="powershell").start()
        self._proc, self._lines = proc, lines

    def close(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass

    def run(self, command: str, timeout: float = 10.0) -> str:
        """Виконати рядок PowerShell; повертає те, що він вивів (в один рядок)."""
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            assert self._proc is not None and self._proc.stdin is not None
            try:
                self._proc.stdin.write(command.encode("utf-8") + b"\n")
                self._proc.stdin.flush()
                line = self._lines.get(timeout=timeout)
            except (OSError, queue.Empty):
                line = None
            if line is None:
                self.close()
                raise PowerShellDown("PowerShell не відповідає")
            if line.startswith("OK"):
                return line[3:]
            raise ControlError(line[4:] if line.startswith("ERR ") else line)


class DemoBackend:
    """Нічого не робить з ПК: лише показує в консолі, що натиснуто."""

    name = "демо"
    os_id = "demo"
    demo = True

    def __init__(self) -> None:
        self._monitors = [
            {"index": 0, "name": "Демо-монітор 27\"", "brightness": 70, "power": True, "off": False},
            {"index": 1, "name": "Демо-монітор 24\"", "brightness": 45, "power": True, "off": False},
        ]
        self._volume = {"level": 35, "muted": False}
        self.cursor, self.scrolled, self.typed = (0, 0), (0, 0), ""  # тачпад і клавіатура (видно в журналі)

    def thread_init(self) -> None:
        pass

    def warnings(self) -> list[str]:
        return []

    # затримки DDC/CI (с): читання одного монітора й запис; для перевірки можна задати через змінні
    READ_S = float(os.environ.get("PULT_DEMO_READ_S") or 0.05)
    WRITE_S = float(os.environ.get("PULT_DEMO_WRITE_S") or 0.06)

    def monitors(self, between=None) -> list[dict]:
        out = []
        for m in self._monitors:
            if between:
                between()
            time.sleep(self.READ_S)
            out.append(dict(m))
        return out

    def set_brightness(self, display: int | None, value: int) -> None:
        time.sleep(self.WRITE_S)  # DDC/CI на справжньому моніторі теж не миттєвий
        for m in self._monitors:
            if (display is None or m["index"] == display) and not m["off"]:
                m["brightness"] = value
        log(f"[демо] яскравість {'усіх моніторів' if display is None else f'монітора {display}'} → {value}%")

    def set_power(self, display: int, on: bool) -> None:
        if not 0 <= display < len(self._monitors):
            raise ControlError("Список моніторів змінився. Онови сторінку.")
        time.sleep(0.3)
        self._monitors[display]["off"] = not on
        log(f"[демо] {self._monitors[display]['name']} {'увімкнено' if on else 'вимкнено'}")

    def power_restore(self) -> None:
        for m in self._monitors:
            if m["off"]:
                self.set_power(m["index"], True)

    def action(self, name: str, times: int = 1) -> None:
        log(f"[демо] дія: {name}" + (f" ×{times}" if times > 1 else ""))
        v = self._volume
        if name == "vol_mute":
            v["muted"] = not v["muted"]
        elif name in ("vol_up", "vol_down"):
            v["level"] = max(0, min(v["level"] + (2 if name == "vol_up" else -2) * times, 100))
            v["muted"] = False

    def volume(self) -> dict | None:
        return dict(self._volume)

    def set_volume(self, level: int | None = None, muted: bool | None = None) -> None:
        if level is not None:
            self._volume["level"] = level
        if muted is not None:
            self._volume["muted"] = muted
        log(f"[демо] гучність → {self._volume['level']}%{' (без звуку)' if self._volume['muted'] else ''}")

    def pointer(self, ops: list[tuple]) -> None:
        parts = []
        for op in ops:
            if op[0] == "move":
                self.cursor = (self.cursor[0] + op[1], self.cursor[1] + op[2])
                parts.append(f"курсор {op[1]:+d},{op[2]:+d}")
            elif op[0] == "scroll":
                self.scrolled = (self.scrolled[0] + op[1], self.scrolled[1] + op[2])
                parts.append(f"прокрутка {op[1]:+d},{op[2]:+d}")
            else:
                parts.append(f"кнопка {op[1]} {op[2]}")
        log("[демо] миша: " + "; ".join(parts))

    def keys(self, ops: list[tuple]) -> str:
        parts = []
        for op in ops:
            if op[0] == "text":
                self.typed += op[1]
                parts.append(f"текст «{op[1]}»")
            else:
                if op[1] == "backspace" and not op[2]:
                    self.typed = self.typed[:-op[3]] if op[3] < len(self.typed) else ""
                elif op[1] == "enter" and not op[2]:
                    self.typed += "\n"
                parts.append("клавіша " + "+".join([*op[2], op[1]]) + (f" ×{op[3]}" if op[3] > 1 else ""))
        log("[демо] клавіатура: " + "; ".join(parts))
        return ""

    def open_url(self, url: str, video: bool = False, launched=None) -> dict:
        log(f"[демо] відкрити в браузері: {url}")
        if launched:
            launched(None)
        return {"browser": None, "playing": None}

    def media_playing(self) -> bool:
        return False

    def tab_key(self, name: str) -> None:
        log(f"[демо] клавіша в новій вкладці: {name}")


def make_backend(demo: bool = False):
    if demo:
        return DemoBackend()
    if sys.platform == "win32":
        from win import WindowsBackend

        return WindowsBackend()
    if sys.platform.startswith("linux"):
        from linux import LinuxBackend

        return LinuxBackend()
    log("Увага: керування є для Windows і Linux. Запускаю демо-режим.")
    return DemoBackend()
