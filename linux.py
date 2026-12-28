"""Керування Linux (Debian/Ubuntu з GNOME, Wayland або X11).

- медіа й перемотка — через MPRIS (D-Bus), тож працює без фокуса на браузері;
- гучність — wpctl (PipeWire) або pactl;
- яскравість — ddcutil (зовнішні монітори, DDC/CI) і logind (екран ноутбука);
- гарячі клавіші YouTube — віртуальна клавіатура /dev/uinput (працює і на Wayland);
- тачпад і клавіатура з телефона — віртуальні миша й клавіатура /dev/uinput; літери набираються
  клавішами тієї розкладки GNOME, у якій вони є (розкладки читає libxkbcommon);
- екран — Mutter (GNOME), сон — systemctl suspend.
Сторонні Python-пакети не потрібні; системні — ставить install-linux.sh.
"""
from __future__ import annotations

import ast
import ctypes
import ctypes.util
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import threading
import time

from controls import SESSION_VARS, ControlError, log, session_env

MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER = "org.mpris.MediaPlayer2.Player"
BROWSER_HINTS = ("chrom", "firefox", "brave", "vivaldi", "opera", "edge", "librewolf", "zen", "yandex")


def run(args: list[str], timeout: float = 5, check: bool = True) -> str:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise ControlError(f"Не встановлено програму {args[0]}. Запусти install-linux.sh.") from None
    except subprocess.TimeoutExpired:
        raise ControlError(f"{args[0]} не відповідає") from None
    if check and p.returncode != 0:
        text = (p.stderr or p.stdout).strip()
        raise ControlError(text.splitlines()[-1] if text else f"{args[0]}: помилка {p.returncode}")
    return p.stdout


def _later(seconds: float, fn) -> None:
    def go():
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            log("Помилка:", e)

    t = threading.Timer(seconds, go)
    t.daemon = True
    t.start()


# ---------------------------------------------------------------- MPRIS (D-Bus)

def _is_browser(bus_name: str) -> bool:
    return any(h in bus_name.lower() for h in BROWSER_HINTS)


def mpris_pids() -> dict[str, int]:
    """Плеєри MPRIS і PID програм, яким вони належать."""
    out = run(["busctl", "--user", "list", "--no-legend", "--no-pager"], check=False)
    players = {}
    for line in out.splitlines():
        parts = line.split()
        # друга колонка — PID; «-» означає, що програма не запущена
        if len(parts) > 1 and parts[0].startswith("org.mpris.MediaPlayer2.") and parts[1].isdigit():
            players[parts[0]] = int(parts[1])
    return players


def mpris_players() -> list[str]:
    return list(mpris_pids())


def mpris_prop(player: str, prop: str):
    out = run(["busctl", "--user", "get-property", player, MPRIS_PATH, MPRIS_PLAYER, prop],
              timeout=2, check=False).strip()
    if out.startswith("s "):
        return out[2:].strip('"')
    if out.startswith("b "):
        return out[2:] == "true"
    return None


def mpris_call(player: str, method: str, *args: str) -> None:
    run(["busctl", "--user", "call", player, MPRIS_PATH, MPRIS_PLAYER, method, *args], timeout=3)


def pick_player() -> str | None:
    """Плеєр, яким керувати: спершу той, що грає; за рівних — браузер (YouTube)."""
    players = mpris_players()
    if not players:
        return None
    rank = {"Playing": 2, "Paused": 1}
    return max(players, key=lambda p: (rank.get(mpris_prop(p, "PlaybackStatus"), 0), _is_browser(p)))


# ---------------------------------------------------------------- посилання з телефона — у браузер

PROC = "/proc"
# з оточення браузера: його дисплей і D-Bus — щоб посилання потрапило саме в нього, а не в новий запуск
BROWSER_ENV = SESSION_VARS + ("XDG_SESSION_DESKTOP", "DESKTOP_SESSION", "MOZ_ENABLE_WAYLAND", "MOZ_DBUS_REMOTE",
                              "GDK_BACKEND")
BROWSER_NAMES = (("firefox", "Firefox"), ("librewolf", "LibreWolf"), ("brave", "Brave"), ("vivaldi", "Vivaldi"),
                 ("opera", "Opera"), ("edge", "Edge"), ("chromium", "Chromium"), ("chrome", "Chrome"),
                 ("yandex", "Yandex"), ("zen", "Zen"))
OPEN_WAIT = 9.0  # с: стільки чекаємо, чи заграє надіслане відео


def browser_name(text: str) -> str | None:
    text = text.lower()
    return next((name for hint, name in BROWSER_NAMES if hint in text), None)


def browser_command(pid: int) -> list[str] | None:
    """Як запустити той самий браузер, що вже працює (PID): тоді посилання відкриється в ньому новою вкладкою."""
    try:
        with open(f"{PROC}/{pid}/root/.flatpak-info", encoding="utf-8", errors="replace") as f:
            m = re.search(r"^name=(\S+)", f.read(), re.M)
        return ["flatpak", "run", m.group(1)] if m and shutil.which("flatpak") else None
    except OSError:
        pass  # не flatpak
    try:
        exe = os.readlink(f"{PROC}/{pid}/exe")
    except OSError:
        return None
    exe = exe.removesuffix(" (deleted)")  # браузер оновився, поки працював
    snap = re.match(r"/snap/([^/]+)/", exe)
    if snap:
        exe = "/snap/bin/" + snap.group(1)
    return [exe] if os.path.isfile(exe) and os.access(exe, os.X_OK) else None


def browser_env(pid: int) -> dict:
    env = session_env()
    try:
        with open(f"{PROC}/{pid}/environ", "rb") as f:
            data = f.read()
    except OSError:
        return env
    for item in data.split(b"\0"):
        name, sep, value = item.decode("utf-8", "replace").partition("=")
        if sep and name in BROWSER_ENV:
            env[name] = value
    return env


def launch(cmd: list[str], env: dict) -> bool:
    try:
        p = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    threading.Thread(target=p.wait, daemon=True).start()  # браузер передасть посилання й завершиться
    return True


def open_url(url: str, video: bool, launched=None) -> dict:
    """Відкрити посилання новою вкладкою. Відео, що грало, — на паузу. Браузер — той, де вже дивились
    відео (Firefox чи Chrome), інакше — браузер за замовчуванням. Для відео ще й чекаємо, чи воно заграло:
    Firefox без дозволу на автовідтворення лишає його на паузі. launched(назва браузера) — щойно браузер запущено."""
    try:
        players = mpris_pids()
    except ControlError:  # немає busctl (systemd): просто браузер за замовчуванням
        players, video = {}, False
    states = {p: mpris_prop(p, "PlaybackStatus") for p in players}
    for p, st in states.items():
        if st == "Playing":
            try:
                mpris_call(p, "Pause")
            except ControlError as e:
                log("Не вдалося поставити на паузу:", e)
    rank = {"Playing": 2, "Paused": 1}
    browser = None
    for p in sorted((p for p in players if _is_browser(p)), key=lambda p: -rank.get(states[p], 0)):
        cmd = browser_command(players[p])
        if cmd and launch(cmd + [url], browser_env(players[p])):
            browser = browser_name(" ".join(cmd)) or browser_name(p) or "браузер"
            break
    else:
        env = session_env()
        if not any(launch([*cmd, url], env) for cmd in (["gio", "open"], ["xdg-open"])):
            raise ControlError("Не вдалося відкрити браузер на ПК.")
    log(f"Телефон надіслав посилання: відкриваю {url}" + (f" у {browser}" if browser else ""))
    if launched:
        launched(browser)
    if not video:  # не відео або не бачимо плеєрів — не чекаємо
        return {"browser": browser, "playing": None}
    end = time.monotonic() + OPEN_WAIT
    while time.monotonic() < end:
        time.sleep(0.4)
        if any(_is_browser(p) and mpris_prop(p, "PlaybackStatus") == "Playing" for p in mpris_players()):
            return {"browser": browser, "playing": True}
    return {"browser": browser, "playing": False}


# ---------------------------------------------------------------- віртуальна клавіатура

EV_SYN, EV_KEY, EV_REL, SYN_REPORT = 0x00, 0x01, 0x02, 0
UI_SET_EVBIT, UI_SET_KEYBIT, UI_SET_RELBIT = 0x40045564, 0x40045565, 0x40045566
UI_DEV_CREATE = 0x5501
BUS_VIRTUAL = 0x06

KEY_LEFTSHIFT = 42
KEY_F, KEY_J, KEY_K, KEY_L, KEY_C, KEY_COMMA, KEY_DOT = 33, 36, 37, 38, 46, 51, 52
KEY_N, KEY_P = 49, 25
KEY_MUTE, KEY_VOLUMEDOWN, KEY_VOLUMEUP = 113, 114, 115
KEY_NEXTSONG, KEY_PLAYPAUSE, KEY_PREVIOUSSONG = 163, 164, 165

MEDIA_KEYS = {
    "media_play_pause": KEY_PLAYPAUSE, "media_next": KEY_NEXTSONG, "media_prev": KEY_PREVIOUSSONG,
    "vol_up": KEY_VOLUMEUP, "vol_down": KEY_VOLUMEDOWN, "vol_mute": KEY_MUTE,
}
YT_KEYS = {
    "yt_back": (KEY_J, False), "yt_forward": (KEY_L, False), "yt_play": (KEY_K, False),
    "yt_fullscreen": (KEY_F, False), "yt_captions": (KEY_C, False),
    "yt_slower": (KEY_COMMA, True), "yt_faster": (KEY_DOT, True),
    # лише для надісланого відео, що ще не грало (server.TAB_ACTIONS): Shift+N / Shift+P — наступне й попереднє
    "yt_next": (KEY_N, True), "yt_prev": (KEY_P, True),
}


class VirtualKeyboard:
    """Клавіатура через /dev/uinput: система бачить її як справжню, тож працює і на Wayland."""

    def __init__(self) -> None:
        self._fd: int | None = None
        self._lock = threading.Lock()

    @staticmethod
    def available() -> bool:
        return os.access("/dev/uinput", os.W_OK)

    def _open(self) -> int:
        if self._fd is not None:
            return self._fd
        try:
            fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            raise ControlError("Немає доступу до віртуальної клавіатури. Запусти install-linux.sh, "
                               "потім вийди з системи й зайди знову.") from None
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_SYN)
        for key in range(1, KEY_MAX_TYPED + 1):  # уся клавіатура: телефон набирає й текст, і поєднання клавіш
            fcntl.ioctl(fd, UI_SET_KEYBIT, key)
        # struct uinput_user_dev: name[80], input_id, ff_effects_max, abs*[64]×4
        os.write(fd, struct.pack("80sHHHHI256i", b"PC Remote keyboard", BUS_VIRTUAL, 0x1209, 0x5052, 1, 0,
                                 *([0] * 256)))
        fcntl.ioctl(fd, UI_DEV_CREATE)
        time.sleep(0.7)  # дати системі помітити нову клавіатуру
        self._fd = fd
        return fd

    def warm(self) -> None:
        try:
            with self._lock:
                self._open()
        except (ControlError, OSError) as e:
            log("Віртуальна клавіатура:", e)

    def _emit(self, fd: int, etype: int, code: int, value: int) -> None:
        os.write(fd, struct.pack("llHHi", 0, 0, etype, code, value))

    def tap(self, key: int, shift: bool = False) -> None:
        with self._lock:
            fd = self._open()
            if shift:
                self._emit(fd, EV_KEY, KEY_LEFTSHIFT, 1)
                self._emit(fd, EV_SYN, SYN_REPORT, 0)
            self._emit(fd, EV_KEY, key, 1)
            self._emit(fd, EV_SYN, SYN_REPORT, 0)
            time.sleep(0.015)
            self._emit(fd, EV_KEY, key, 0)
            self._emit(fd, EV_SYN, SYN_REPORT, 0)
            if shift:
                self._emit(fd, EV_KEY, KEY_LEFTSHIFT, 0)
                self._emit(fd, EV_SYN, SYN_REPORT, 0)

    def _key(self, fd: int, code: int, down: bool) -> None:
        self._emit(fd, EV_KEY, code, 1 if down else 0)
        self._emit(fd, EV_SYN, SYN_REPORT, 0)

    def press(self, mods: list[int], key: int, times: int = 1, gap: float = 0.012) -> None:
        """Поєднання клавіш: тримаємо модифікатори (Ctrl, Alt…) і times разів тиснемо key."""
        with self._lock:
            fd = self._open()
            for m in mods:
                self._key(fd, m, True)
            try:
                for i in range(times):
                    if i:
                        time.sleep(gap)
                    self._key(fd, key, True)
                    time.sleep(0.008)
                    self._key(fd, key, False)
            finally:
                for m in reversed(mods):
                    self._key(fd, m, False)

    def type_keys(self, items: list[tuple[int, bool, bool]]) -> None:
        """Набрати літери: [(клавіша, із Shift, з AltGr)]."""
        with self._lock:
            fd = self._open()
            for key, shift, altgr in items:
                mods = ([KEY_LEFTSHIFT] if shift else []) + ([KEY_RIGHTALT] if altgr else [])
                for m in mods:
                    self._key(fd, m, True)
                self._key(fd, key, True)
                time.sleep(0.004)
                self._key(fd, key, False)
                for m in reversed(mods):
                    self._key(fd, m, False)
                time.sleep(0.003)


# ---------------------------------------------------------------- тачпад і клавіатура з телефона

KEY_MAX_TYPED = 248  # KEY_MICMUTE: усі звичайні клавіші
KEY_ESC, KEY_BACKSPACE, KEY_TAB, KEY_ENTER, KEY_SPACE = 1, 14, 15, 28, 57
KEY_LEFTCTRL, KEY_LEFTALT, KEY_RIGHTALT, KEY_LEFTMETA = 29, 56, 100, 125
KEY_CODES = {
    "esc": KEY_ESC, "minus": 12, "equal": 13, "backspace": KEY_BACKSPACE, "tab": KEY_TAB, "enter": KEY_ENTER,
    "space": KEY_SPACE, "home": 102, "up": 103, "pgup": 104, "left": 105, "right": 106, "end": 107, "down": 108,
    "pgdn": 109, "insert": 110, "delete": 111, **{f"f{i}": 58 + i for i in range(1, 11)}, "f11": 87, "f12": 88,
    **dict(zip("1234567890", range(2, 12))), **dict(zip("qwertyuiop", range(16, 26))),
    **dict(zip("asdfghjkl", range(30, 39))), **dict(zip("zxcvbnm", range(44, 51))),
}
MOD_CODES = {"ctrl": KEY_LEFTCTRL, "alt": KEY_LEFTALT, "shift": KEY_LEFTSHIFT, "super": KEY_LEFTMETA}
# Розкладка US, коли libxkbcommon немає: клавіші рядами, без Shift і з Shift
US_ROWS = [("`1234567890-=", "~!@#$%^&*()_+", [41, *range(2, 14)]), ("qwertyuiop[]\\", "QWERTYUIOP{}|", [*range(16, 28), 43]),
           ("asdfghjkl;'", 'ASDFGHJKL:"', list(range(30, 41))), ("zxcvbnm,./", "ZXCVBNM<>?", list(range(44, 54)))]

BTN_LEFT, BTN_RIGHT, BTN_MIDDLE = 0x110, 0x111, 0x112
REL_X, REL_Y, REL_HWHEEL, REL_WHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES = 0, 1, 6, 8, 11, 12
BUTTON_CODES = {"left": BTN_LEFT, "right": BTN_RIGHT, "middle": BTN_MIDDLE}


class VirtualMouse:
    """Миша через /dev/uinput (тачпад на телефоні): система бачить її як справжню, і на Wayland теж."""

    def __init__(self) -> None:
        self._fd: int | None = None
        self._lock = threading.Lock()
        self._wheel = [0, 0]  # недокручене до цілого «клацання» коліщатка (для старих програм)

    available = staticmethod(VirtualKeyboard.available)

    def _open(self) -> int:
        if self._fd is not None:
            return self._fd
        try:
            fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            raise ControlError("Тачпад запрацює після install-linux.sh і повторного входу в систему.") from None
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_REL)
        fcntl.ioctl(fd, UI_SET_EVBIT, EV_SYN)
        for b in BUTTON_CODES.values():
            fcntl.ioctl(fd, UI_SET_KEYBIT, b)
        for r in (REL_X, REL_Y, REL_HWHEEL, REL_WHEEL, REL_WHEEL_HI_RES, REL_HWHEEL_HI_RES):
            fcntl.ioctl(fd, UI_SET_RELBIT, r)
        os.write(fd, struct.pack("80sHHHHI256i", b"PC Remote mouse", BUS_VIRTUAL, 0x1209, 0x5053, 1, 0, *([0] * 256)))
        fcntl.ioctl(fd, UI_DEV_CREATE)
        time.sleep(0.7)
        self._fd = fd
        return fd

    def warm(self) -> None:
        try:
            with self._lock:
                self._open()
        except (ControlError, OSError) as e:
            log("Віртуальна миша:", e)

    def _emit(self, fd: int, etype: int, code: int, value: int) -> None:
        os.write(fd, struct.pack("llHHi", 0, 0, etype, code, value))

    def run(self, ops: list[tuple]) -> None:
        with self._lock:
            fd = self._open()
            for op in ops:
                if op[0] == "move":
                    if op[1]:
                        self._emit(fd, EV_REL, REL_X, op[1])
                    if op[2]:
                        self._emit(fd, EV_REL, REL_Y, op[2])
                    self._emit(fd, EV_SYN, SYN_REPORT, 0)
                elif op[0] == "scroll":
                    self._scroll(fd, op[1], op[2])
                else:
                    self._button(fd, BUTTON_CODES[op[1]], op[2])

    def _scroll(self, fd: int, sx: int, sy: int) -> None:
        # плавна прокрутка (1/120 клацання) і, для старих програм, цілі клацання; коліщатко «вгору» — додатне
        for axis, hi, lo, v in ((0, REL_HWHEEL_HI_RES, REL_HWHEEL, sx), (1, REL_WHEEL_HI_RES, REL_WHEEL, -sy)):
            if not v:
                continue
            self._emit(fd, EV_REL, hi, v)
            self._wheel[axis] += v
            notches = int(self._wheel[axis] / 120)
            if notches:
                self._wheel[axis] -= notches * 120
                self._emit(fd, EV_REL, lo, notches)
        self._emit(fd, EV_SYN, SYN_REPORT, 0)

    def _button(self, fd: int, code: int, do: str) -> None:
        def press(down: bool) -> None:
            self._emit(fd, EV_KEY, code, 1 if down else 0)
            self._emit(fd, EV_SYN, SYN_REPORT, 0)

        if do in ("down", "up"):
            press(do == "down")
            return
        for i in range(2 if do == "double" else 1):
            if i:
                time.sleep(0.04)
            press(True)
            time.sleep(0.012)
            press(False)


def gsettings(schema: str, key: str):
    """Значення з налаштувань GNOME (None, якщо немає gsettings чи такого ключа)."""
    try:
        out = run(["gsettings", "get", schema, key], timeout=3).strip()
    except ControlError:
        return None
    out = re.sub(r"^@\S+\s+", "", out)  # «@a(ss) []» — порожній список з типом
    try:
        return ast.literal_eval(out)
    except (ValueError, SyntaxError):
        return None


class _RuleNames(ctypes.Structure):
    _fields_ = [("rules", ctypes.c_char_p), ("model", ctypes.c_char_p), ("layout", ctypes.c_char_p),
                ("variant", ctypes.c_char_p), ("options", ctypes.c_char_p)]


def _xkb():
    name = ctypes.util.find_library("xkbcommon") or "libxkbcommon.so.0"
    lib = ctypes.CDLL(name)
    P, U = ctypes.c_void_p, ctypes.c_uint32
    for fn, res, args in (("xkb_context_new", P, [ctypes.c_int]), ("xkb_context_unref", None, [P]),
                          ("xkb_keymap_new_from_names", P, [P, ctypes.POINTER(_RuleNames), ctypes.c_int]),
                          ("xkb_keymap_unref", None, [P]), ("xkb_keymap_min_keycode", U, [P]),
                          ("xkb_keymap_max_keycode", U, [P]), ("xkb_keymap_num_layouts", U, [P]),
                          ("xkb_keymap_num_layouts_for_key", U, [P, U]), ("xkb_keymap_num_levels_for_key", U, [P, U, U]),
                          ("xkb_keymap_key_get_syms_by_level", ctypes.c_int, [P, U, U, U, ctypes.POINTER(ctypes.POINTER(U))]),
                          ("xkb_keysym_to_utf32", U, [U]), ("xkb_keymap_mod_get_index", U, [P, ctypes.c_char_p])):
        f = getattr(lib, fn)
        f.restype, f.argtypes = res, args
    try:
        f = lib.xkb_keymap_key_get_mods_for_level  # libxkbcommon 1.0+
        f.restype, f.argtypes = ctypes.c_size_t, [P, U, U, U, ctypes.POINTER(U), ctypes.c_size_t]
    except AttributeError:
        pass
    return lib


ISO_LEVEL3_SHIFT = 0xFE03


def xkb_tables(layouts: list[str], variants: list[str], options: str) -> list[dict]:
    """Для кожної розкладки: літера → (клавіша evdev, із Shift, з AltGr). Порядок розкладок — як у GNOME."""
    try:
        lib = _xkb()
    except OSError:
        return [us_table()]
    ctx = lib.xkb_context_new(0)
    if not ctx:
        return [us_table()]
    names = _RuleNames(b"evdev", b"pc105", ",".join(layouts).encode(), ",".join(variants).encode(), options.encode())
    km = lib.xkb_keymap_new_from_names(ctx, ctypes.byref(names), 0)
    if not km:
        lib.xkb_context_unref(ctx)
        return [us_table()]
    try:
        invalid = 0xFFFFFFFF
        idx = {n: lib.xkb_keymap_mod_get_index(km, n.encode()) for n in ("Shift", "Mod5", "LevelThree")}
        bit = {n: (1 << i if i != invalid else 0) for n, i in idx.items()}
        shift, l3 = bit["Shift"], bit["Mod5"] | bit["LevelThree"]
        syms = ctypes.POINTER(ctypes.c_uint32)()
        mods_for = getattr(lib, "xkb_keymap_key_get_mods_for_level", None)
        masks = (ctypes.c_uint32 * 8)()

        def sym(kc: int, g: int, level: int) -> int:
            n = lib.xkb_keymap_num_layouts_for_key(km, kc)
            if not n:
                return 0
            return syms[0] if lib.xkb_keymap_key_get_syms_by_level(km, kc, g % n, level, ctypes.byref(syms)) >= 1 else 0

        def level_mods(kc: int, g: int, level: int):
            if not mods_for:
                return [(False, False), (True, False), (False, True), (True, True)][level] if level < 4 else None
            n = lib.xkb_keymap_num_layouts_for_key(km, kc)
            for m in masks[:mods_for(km, kc, g % n, level, masks, 8)]:
                if not m & ~(shift | l3):  # лише Shift і AltGr (не Caps Lock тощо)
                    return bool(m & shift), bool(m & l3)
            return None

        tables = []
        lo, hi = lib.xkb_keymap_min_keycode(km), min(lib.xkb_keymap_max_keycode(km), KEY_MAX_TYPED + 8)
        for g in range(lib.xkb_keymap_num_layouts(km)):
            has_l3 = sym(KEY_RIGHTALT + 8, g, 0) == ISO_LEVEL3_SHIFT
            table: dict[str, tuple[int, bool, bool]] = {}
            for kc in range(max(lo, 9), hi + 1):  # evdev = xkb − 8; спершу основний блок, цифровий — пізніше
                n = lib.xkb_keymap_num_layouts_for_key(km, kc)
                if not n:
                    continue
                for level in range(lib.xkb_keymap_num_levels_for_key(km, kc, g % n)):
                    cp = lib.xkb_keysym_to_utf32(sym(kc, g, level))
                    if cp < 32 or cp == 127:
                        continue
                    ch = chr(cp)
                    if ch in table:
                        continue
                    mods = level_mods(kc, g, level)
                    if mods is None or (mods[1] and not has_l3):
                        continue
                    table[ch] = (kc - 8, *mods)
            tables.append(table)
        return tables or [us_table()]
    finally:
        lib.xkb_keymap_unref(km)
        lib.xkb_context_unref(ctx)


def us_table() -> dict:
    table = {" ": (KEY_SPACE, False, False)}
    for low, high, codes in US_ROWS:
        for a, b, code in zip(low, high, codes):
            table[a] = (code, False, False)
            table[b] = (code, True, False)
    return table


def parse_accel(accel: str):
    """«<Super>space» → ([модифікатори evdev], клавіша evdev) або None."""
    mods = []
    for m in re.findall(r"<(\w+)>", accel):
        code = {"super": KEY_LEFTMETA, "mod4": KEY_LEFTMETA, "control": KEY_LEFTCTRL, "primary": KEY_LEFTCTRL,
                "ctrl": KEY_LEFTCTRL, "alt": KEY_LEFTALT, "mod1": KEY_LEFTALT, "shift": KEY_LEFTSHIFT}.get(m.lower())
        if code is None:
            return None
        mods.append(code)
    key = re.sub(r"<\w+>", "", accel).strip().lower()
    code = KEY_CODES.get(key) or {"tab": KEY_TAB}.get(key)
    return (mods, code) if mods and code else None


class LayoutTyper:
    """Набирає текст з телефона клавішами віртуальної клавіатури. Літеру шукаємо в поточній розкладці
    GNOME; немає — перемикаємо на розкладку, де вона є (комбінацією GNOME, зазвичай Super+Пробіл),
    а коли набір закінчено, повертаємо розкладку, що була."""

    RESTORE_S = 2.0

    def __init__(self, keyboard: VirtualKeyboard) -> None:
        self.kb = keyboard
        self._lock = threading.Lock()
        self._tables: tuple | None = None   # (ключ розкладок, таблиці)
        self._home: tuple | None = None      # розкладка людини, якщо ми її перемкнули
        self._timer: threading.Timer | None = None

    def state(self) -> dict:
        srcs = gsettings("org.gnome.desktop.input-sources", "sources") or []
        xkb = [s[1] for s in srcs if isinstance(s, tuple) and len(s) == 2 and s[0] == "xkb"][:4] or ["us"]
        mru = [s for s in (gsettings("org.gnome.desktop.input-sources", "mru-sources") or [])
               if isinstance(s, tuple) and len(s) == 2] or [("xkb", x) for x in xkb]
        opts = gsettings("org.gnome.desktop.input-sources", "xkb-options") or []
        cur = mru[0][1] if mru and mru[0][0] == "xkb" and mru[0][1] in xkb else xkb[0]
        return {"ids": xkb, "mru": mru, "current": xkb.index(cur), "options": ",".join(o for o in opts if isinstance(o, str))}

    def tables(self, st: dict) -> list[dict]:
        key = (tuple(st["ids"]), st["options"])
        if not self._tables or self._tables[0] != key:
            lv = [(x.split("+", 1) + [""])[:2] for x in st["ids"]]
            self._tables = (key, xkb_tables([a for a, _ in lv], [b for _, b in lv], st["options"]))
        return self._tables[1]

    def type(self, text: str) -> list[str]:
        """Набрати текст; повертає літери, яких немає в жодній розкладці ПК."""
        with self._lock:
            if self._timer:
                self._timer.cancel()
            st = self.state()
            tables = self.tables(st)
            cur = min(st["current"], len(tables) - 1)
            plan: list[list] = []  # [розкладка або None (будь-яка), [клавіші]]
            missing = []
            for ch in text:
                if ch in "\n\t":
                    g, item = None, ((KEY_ENTER if ch == "\n" else KEY_TAB), False, False)
                else:
                    # лишаємось у розкладці, якою щойно набирали («youtube.com»: крапка є і в українській, але
                    # перемикатись заради неї не варто), далі — поточна, далі — будь-яка, де ця літера є
                    prev = plan[-1][0] if plan and plan[-1][0] is not None else cur
                    g = next((i for i in (prev, cur, *range(len(tables))) if ch in tables[i]), -1)
                    if g < 0:
                        missing.append(ch)
                        continue
                    item = tables[g][ch]
                    if plan and plan[-1][0] is None:
                        plan[-1][0] = g
                if plan and (g is None or plan[-1][0] == g):
                    plan[-1][1].append(item)
                else:
                    plan.append([g, [item]])
            for g, items in plan:
                if g is not None and g != cur:
                    st = self._switch(st, g)
                    cur = g
                self.kb.type_keys(items)
            if self._home is not None:
                self._timer = threading.Timer(self.RESTORE_S, self._restore)
                self._timer.daemon = True
                self._timer.start()
            return missing

    def _switch(self, st: dict, g: int, remember: bool = True) -> dict:
        target = ("xkb", st["ids"][g])
        accels = gsettings("org.gnome.desktop.wm.keybindings", "switch-input-source") or []
        accel = next((a for a in map(parse_accel, accels) if a), None)
        if accel is None or target not in st["mru"]:
            raise ControlError(f"Щоб набрати ці літери, перемкни на ПК розкладку на «{st['ids'][g]}».")
        if remember and self._home is None:
            self._home = ("xkb", st["ids"][st["current"]])
        # Super+Пробіл одразу перемикає на попередню розкладку; на дальшу — Пробіл ще раз, не відпускаючи Super
        self.kb.press(accel[0], accel[1], times=st["mru"].index(target), gap=0.09)
        for _ in range(10):
            time.sleep(0.05)
            st = self.state()
            if st["mru"] and st["mru"][0] == target:
                return st
        raise ControlError(f"Не вдалося перемкнути розкладку на ПК. Перемкни на «{st['ids'][g]}» вручну.")

    def _restore(self) -> None:
        with self._lock:
            home, self._home = self._home, None
            if home is None:
                return
            try:
                st = self.state()
                if st["mru"] and st["mru"][0] != home and home[1] in st["ids"]:
                    self._switch(st, st["ids"].index(home[1]), remember=False)
            except ControlError as e:
                log("Розкладка:", e)


# ---------------------------------------------------------------- яскравість

I2C_SLAVE = 0x0703
DDC_ADDR = 0x37      # DDC/CI на шині I2C монітора
DDC_GAP = 0.05       # с: стільки монітору треба між командами (за стандартом DDC/CI)
VCP_BRIGHTNESS = 0x10


def _drm_signature() -> str:
    """Які монітори підключено (роз'єм + EDID): дешево, з /sys. Змінилось — шукаємо монітори заново."""
    parts = []
    for path in sorted(glob.glob("/sys/class/drm/card*-*")):
        try:
            with open(os.path.join(path, "status")) as f:
                if f.read().strip() != "connected":
                    continue
            with open(os.path.join(path, "edid"), "rb") as f:
                edid = f.read()
        except OSError:
            continue
        parts.append(os.path.basename(path) + ":" + hashlib.md5(edid).hexdigest()[:10])
    return ",".join(parts)


class LinuxBrightness:
    """Зовнішні монітори — ddcutil (DDC/CI), екран ноутбука — /sys/class/backlight + logind.

    Окремий монітор вимикається так, щоб вікна лишились на місці: зовнішній — командою DDC/CI
    «режим живлення» (VCP D6), екран ноутбука — підсвіткою 0. Якщо монітор команду ігнорує,
    GNOME вимикає його вихід (як у Параметрах → Дисплеї; вікна переїдуть на інший монітор).
    """

    def __init__(self) -> None:
        self._displays: list[dict] | None = None
        self._detected_at = 0.0
        self._ddc_max: dict[str, int] = {}
        self._off: dict[str, dict] = {}  # ключ монітора → як його вимкнули (так само й увімкнемо)
        self._last: dict[str, int | None] = {}  # остання відома яскравість
        self._signature = ""
        self._redetect_at = 0.0          # коли можна шукати заново через помилку DDC/CI
        self._i2c: dict[str, int] = {}   # шина → відкритий /dev/i2c-N
        self._direct: dict[str, bool] = {}  # шина → чи працює DDC/CI напряму (без ddcutil)
        self._ddc_ready: dict[str, float] = {}  # шина → коли монітор прийме наступну команду

    def thread_init(self) -> None:
        pass

    @staticmethod
    def _key(d: dict) -> str:
        return f"bl:{d['dev']}" if d["kind"] == "backlight" else f"ddc:{d['bus']}"

    def _detect(self) -> list[dict]:
        displays = []
        for path in sorted(glob.glob("/sys/class/backlight/*")):
            displays.append({"kind": "backlight", "path": path, "dev": os.path.basename(path),
                             "name": "Екран ноутбука"})
        if shutil.which("ddcutil"):
            out = run(["ddcutil", "detect", "--brief"], timeout=30, check=False)
            for block in re.split(r"\n(?=\S)", out):
                if not block.startswith("Display "):
                    continue  # «Invalid display» — монітор без DDC/CI
                bus = re.search(r"/dev/i2c-(\d+)", block)
                if not bus:
                    continue
                d = {"kind": "ddc", "bus": bus.group(1), "name": "Монітор", "model": "", "connector": ""}
                mon = re.search(r"Monitor:\s*(.+)", block)
                if mon:
                    parts = [p.strip() for p in mon.group(1).split(":")]
                    d["model"] = parts[1] if len(parts) > 1 else ""
                    d["name"] = d["model"] or parts[0] or d["name"]
                conn = re.search(r"DRM[ _]connector:\s*(?:card\d+-)?(\S+)", block)
                if conn:
                    d["connector"] = conn.group(1)  # як у ядрі: DP-1, HDMI-A-1
                displays.append(d)
        return displays

    def _list(self) -> list[dict]:
        """Монітори. Шукати заново (ddcutil detect — це секунди) лише коли щось змінилося:
        підключили чи відключили монітор, або котрийсь перестав відповідати."""
        now = time.monotonic()
        sig = _drm_signature()
        if (self._displays is None or sig != self._signature or now - self._detected_at > 3600
                or (not sig and now - self._detected_at > 300)
                or (self._redetect_at and now >= self._redetect_at)):
            self._redetect_at = 0.0
            self._signature = sig
            self._close_i2c()
            displays = self._detect()
            seen = {self._key(d) for d in displays}
            # вимкнений монітор міг перестати відповідати — лишаємо його, щоб можна було увімкнути
            displays += [st["display"] for key, st in self._off.items() if key not in seen]
            self._displays = displays
            self._detected_at = now
        return self._displays

    def _get(self, d: dict) -> int | None:
        try:
            if d["kind"] == "backlight":
                cur = int(open(os.path.join(d["path"], "brightness")).read())
                top = int(open(os.path.join(d["path"], "max_brightness")).read())
                return round(cur * 100 / top) if top else None
            got = self._ddc_get(d["bus"], VCP_BRIGHTNESS)
            if got is None:
                out = run(["ddcutil", "--bus", d["bus"], "getvcp", "10", "--brief"], timeout=10)
                m = re.search(r"VCP\s+10\s+C\s+(\d+)\s+(\d+)", out)
                if not m:
                    return None
                got = int(m.group(1)), int(m.group(2))
            cur, top = got[0], got[1] or 100
            self._ddc_max[d["bus"]] = top
            return round(cur * 100 / top)
        except (OSError, ValueError, ControlError):
            if not self._redetect_at:  # монітор міг зникнути — пошукаємо заново, але не частіше ніж раз на хвилину
                self._redetect_at = time.monotonic() + 60
            return None

    # ------------------------------------------------ DDC/CI напряму через /dev/i2c-N
    # ddcutil на кожну команду — окрема програма (сотні мс), тож повзунок «їде» ривками.
    # Напряму команда займає кілька мс; якщо так не вийде (немає доступу, шину тримає драйвер), — ddcutil.

    def _close_i2c(self) -> None:
        for fd in self._i2c.values():
            try:
                os.close(fd)
            except OSError:
                pass
        self._i2c.clear()

    def _i2c_fd(self, bus: str) -> int | None:
        if self._direct.get(bus) is False:
            return None
        fd = self._i2c.get(bus)
        if fd is None:
            try:
                fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
            except OSError:
                self._direct[bus] = False
                return None
            try:
                fcntl.ioctl(fd, I2C_SLAVE, DDC_ADDR)
            except OSError:  # адресу тримає драйвер ядра (ddcci) — хай працює ddcutil
                os.close(fd)
                self._direct[bus] = False
                return None
            self._i2c[bus] = fd
        return fd

    def _ddc_send(self, bus: str, fd: int, data: bytes) -> None:
        wait = self._ddc_ready.get(bus, 0.0) - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        packet = bytes([0x51, 0x80 | len(data)]) + data
        check = DDC_ADDR << 1
        for b in packet:
            check ^= b
        try:
            os.write(fd, packet + bytes([check]))
        finally:
            self._ddc_ready[bus] = time.monotonic() + DDC_GAP

    def _ddc_set(self, bus: str, code: int, value: int) -> bool:
        """Записати VCP напряму. False — не вийшло (тоді ddcutil)."""
        fd = self._i2c_fd(bus)
        if fd is None:
            return False
        for attempt in range(2):
            try:
                self._ddc_send(bus, fd, bytes([0x03, code, (value >> 8) & 0xFF, value & 0xFF]))
                self._direct[bus] = True
                return True
            except OSError:
                time.sleep(DDC_GAP)
        return False

    def _ddc_get(self, bus: str, code: int) -> tuple[int, int] | None:
        """Прочитати VCP напряму: (поточне, максимум). None — не вийшло (тоді ddcutil)."""
        fd = self._i2c_fd(bus)
        if fd is None:
            return None
        for attempt in range(3):
            try:
                self._ddc_send(bus, fd, bytes([0x01, code]))
                time.sleep(0.04)  # стандарт: відповідь — не раніше ніж за 40 мс
                r = os.read(fd, 11)
            except OSError:
                time.sleep(DDC_GAP)
                continue
            if len(r) < 11 or r[1] & 0x7F == 0:  # «порожня» відповідь: монітор зайнятий
                time.sleep(DDC_GAP)
                continue
            check = 0
            for b in r[:10]:
                check ^= b
            if (r[1] & 0x7F == 8 and r[2] == 0x02 and r[3] == 0 and r[4] == code
                    and r[10] in (check, check ^ 0x50)):
                self._direct[bus] = True
                return (r[8] << 8) | r[9], (r[6] << 8) | r[7]
            time.sleep(DDC_GAP)
        return None

    def monitors(self, between=None) -> list[dict]:
        displays = self._list()
        if not displays:
            if not shutil.which("ddcutil"):
                raise ControlError("Для яскравості потрібен ddcutil. Запусти install-linux.sh.")
            raise ControlError("Монітор не відповідає по DDC/CI. Увімкни DDC/CI в меню монітора "
                               "й перевір, що запускав install-linux.sh.")
        result = []
        for i, d in enumerate(displays):
            if between:
                between()  # нове значення з повзунка — не чекаючи кінця читання
            key = self._key(d)
            off = key in self._off
            if off:  # вимкнений монітор не смикаємо: показуємо яскравість, яка була
                value = self._last.get(key)
            else:
                value = self._get(d)
                if value is not None:
                    self._last[key] = value
            result.append({"index": i, "name": d["name"], "brightness": value, "power": True, "off": off})
        return result

    def _backlight_raw(self, d: dict, raw: int) -> None:
        try:
            run(["busctl", "call", "org.freedesktop.login1", "/org/freedesktop/login1/session/auto",
                 "org.freedesktop.login1.Session", "SetBrightness", "ssu", "backlight", d["dev"], str(raw)])
        except ControlError:
            with open(os.path.join(d["path"], "brightness"), "w") as f:
                f.write(str(raw))

    def set_brightness(self, display: int | None, value: int) -> None:
        displays = self._displays if self._displays is not None else self._list()  # без пошуку: швидко
        targets = displays if display is None else displays[display:display + 1]
        for d in targets:
            if self._key(d) in self._off:
                continue  # інакше вимкнений екран ноутбука засвітився б знову
            if d["kind"] == "backlight":
                top = int(open(os.path.join(d["path"], "max_brightness")).read())
                self._backlight_raw(d, max(1, round(value * top / 100)))  # 0 часто повністю гасить підсвітку
            else:
                top = self._ddc_max.get(d["bus"], 100)
                raw = round(value * top / 100)
                if not self._ddc_set(d["bus"], VCP_BRIGHTNESS, raw):
                    run(["ddcutil", "--bus", d["bus"], "setvcp", "10", str(raw), "--noverify"], timeout=10)

    # ------------------------------------------------ вимкнути / увімкнути окремий монітор

    def set_power(self, display: int, on: bool) -> None:
        displays = self._list()
        if not 0 <= display < len(displays):
            raise ControlError("Список моніторів змінився. Онови сторінку.")
        d = displays[display]
        key = self._key(d)
        if on:
            self._power_on(d, self._off.pop(key, None))
        elif key not in self._off:
            self._off[key] = self._power_off(d)

    def power_restore(self) -> None:
        """Увімкнути все, що вимикали окремо (кнопка «Увімкнути» для всіх екранів)."""
        for key in list(self._off):
            st = self._off.pop(key)
            try:
                self._power_on(st["display"], st)
            except ControlError as e:
                log(f"Не вдалося увімкнути «{st['display']['name']}»:", e)

    def _power_off(self, d: dict) -> dict:
        state = {"display": d, "how": ""}
        if d["kind"] == "backlight":
            try:
                state["raw"] = int(open(os.path.join(d["path"], "brightness")).read())
                self._backlight_raw(d, 0)
                state["how"] = "backlight"
                log("Екран ноутбука вимкнено (підсвітка 0)")
                return state
            except (OSError, ValueError, ControlError) as e:
                log("Підсвітку екрана ноутбука не вимкнути:", e)
        else:
            try:
                run(["ddcutil", "--bus", d["bus"], "setvcp", "D6", "04", "--noverify"], timeout=10)
                time.sleep(1.5)  # даємо монітору заснути, тоді перевіряємо
                if self._ddc_power(d) != 1:
                    state["how"] = "ddc"
                    log(f"«{d['name']}» вимкнено через DDC/CI")
                    return state
                log(f"«{d['name']}» не виконав команду DDC/CI на вимкнення")
            except ControlError as e:
                log(f"«{d['name']}» не вимикається через DDC/CI:", e)
        try:
            state["config"] = mutter_disable(d)
        except ControlError as e:
            raise ControlError(f"«{d['name']}» не вимикається окремо: {e}") from None
        state["how"] = "mutter"
        log(f"«{d['name']}» вимкнено в налаштуваннях дисплеїв GNOME")
        return state

    def _power_on(self, d: dict, state: dict | None) -> None:
        how = state["how"] if state else ""
        if how == "mutter":
            mutter_restore(state["config"])
        if d["kind"] == "backlight":
            if how != "mutter":
                top = int(open(os.path.join(d["path"], "max_brightness")).read())
                raw = (state or {}).get("raw") or round(top * (self._last.get(self._key(d)) or 50) / 100)
                self._backlight_raw(d, max(1, raw))
        else:  # і після GNOME: монітор міг заснути й від команди DDC/CI
            try:
                run(["ddcutil", "--bus", d["bus"], "setvcp", "D6", "01", "--noverify"], timeout=10)
            except ControlError:
                if how != "mutter":
                    raise
        log(f"«{d['name']}» увімкнено")

    def _ddc_power(self, d: dict) -> int | None:
        """Режим живлення з монітора: 1 — увімкнений, 4/5 — вимкнений; None — не відповів."""
        try:
            out = run(["ddcutil", "--bus", d["bus"], "getvcp", "D6", "--brief"], timeout=8)
        except ControlError:
            return None
        m = re.search(r"VCP\s+D6\s+SNC\s+x([0-9a-fA-F]+)", out)
        return int(m.group(1), 16) if m else None


# ---------------------------------------------------------------- дисплеї GNOME (Mutter)

MUTTER = ["org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig", "org.gnome.Mutter.DisplayConfig"]
INTERNAL = ("eDP", "LVDS", "DSI")


def _v(value):
    """Значення з variant у JSON від busctl."""
    return value.get("data") if isinstance(value, dict) and "data" in value else value


def _mutter_state() -> tuple[int, list, list, dict]:
    try:
        out = run(["busctl", "--user", "--json=short", "call", *MUTTER, "GetCurrentState"], timeout=10)
        serial, monitors, logical, props = json.loads(out)["data"]
    except (ValueError, KeyError, TypeError):
        raise ControlError("GNOME повернув незрозумілий список дисплеїв") from None
    except ControlError:
        raise ControlError("налаштування дисплеїв доступні лише в GNOME") from None
    return serial, monitors, logical, props


def _mutter_config(monitors: list, logical: list) -> list[dict]:
    """Поточне розташування у вигляді, який можна віддати назад в ApplyMonitorsConfig."""
    modes = {}
    for spec, mode_list, _props in monitors:
        for mode in mode_list:
            if _v(mode[6].get("is-current")):
                modes[spec[0]] = mode[0]
    config = []
    for x, y, scale, transform, primary, specs, _props in logical:
        mons = []
        for spec in specs:
            if spec[0] not in modes:
                raise ControlError("не вдалося прочитати режим дисплея")
            mons.append([spec[0], modes[spec[0]]])
        config.append({"x": x, "y": y, "scale": scale, "transform": transform, "primary": bool(primary),
                       "monitors": mons})
    return config


def _mutter_apply(serial: int, config: list[dict], props: dict) -> None:
    args = ["busctl", "--user", "call", *MUTTER, "ApplyMonitorsConfig", "uua(iiduba(ssa{sv}))a{sv}",
            str(serial), "1", str(len(config))]  # 1 — тимчасово: у monitors.xml не записуємо
    for lm in config:
        args += [str(lm["x"]), str(lm["y"]), repr(float(lm["scale"])), str(lm["transform"]),
                 "true" if lm["primary"] else "false", str(len(lm["monitors"]))]
        for connector, mode in lm["monitors"]:
            args += [connector, mode, "0"]
    if _v(props.get("supports-changing-layout-mode")) and "layout-mode" in props:
        args += ["1", "layout-mode", "u", str(_v(props["layout-mode"]))]
    else:
        args += ["0"]
    try:
        run(args, timeout=15)
    except ControlError as e:
        raise ControlError(f"GNOME не змінив налаштування дисплеїв ({e})") from None


def _mutter_connector(d: dict, monitors: list) -> str:
    names = [spec[0] for spec, _modes, _props in monitors]
    if d["kind"] == "backlight":
        found = [n for n in names if n.startswith(INTERNAL)]
    else:
        conn = d.get("connector", "")
        variants = {conn, conn.replace("HDMI-A-", "HDMI-"), conn.replace("HDMI-", "HDMI-A-")} - {""}
        found = [n for n in names if n in variants]
        if not found and d.get("model"):
            found = [spec[0] for spec, _m, _p in monitors if spec[2] == d["model"]]
    if len(found) != 1:
        raise ControlError("GNOME не знайшов цей монітор серед дисплеїв")
    return found[0]


def mutter_disable(d: dict) -> list[dict]:
    """Вимкнути вихід монітора, як у Параметрах → Дисплеї. Повертає попереднє розташування."""
    serial, monitors, logical, props = _mutter_state()
    connector = _mutter_connector(d, monitors)
    before = _mutter_config(monitors, logical)
    after = []
    for lm in before:
        mons = [m for m in lm["monitors"] if m[0] != connector]
        if mons:
            after.append(dict(lm, monitors=mons))
    if not any(m[0] == connector for lm in before for m in lm["monitors"]):
        raise ControlError("він уже вимкнений у GNOME")
    if not after:
        raise ControlError("це єдиний увімкнений монітор — для нього є кнопка «Вимкнути екран»")
    if not any(lm["primary"] for lm in after):
        after[0]["primary"] = True
    dx, dy = min(lm["x"] for lm in after), min(lm["y"] for lm in after)
    for lm in after:  # GNOME хоче, щоб розташування починалося з (0, 0)
        lm["x"] -= dx
        lm["y"] -= dy
    _mutter_apply(serial, after, props)
    return before


def mutter_restore(before: list[dict]) -> None:
    serial, monitors, _logical, props = _mutter_state()
    present = {spec[0] for spec, _modes, _props in monitors}
    config = []
    for lm in before:
        mons = [m for m in lm["monitors"] if m[0] in present]
        if mons:
            config.append(dict(lm, monitors=mons))
    if config:
        _mutter_apply(serial, config, props)


# ---------------------------------------------------------------- усе разом

class LinuxBackend(LinuxBrightness):
    name = "Linux"
    os_id = "linux"
    demo = False

    def __init__(self) -> None:
        super().__init__()
        self.keyboard = VirtualKeyboard()
        self.mouse = VirtualMouse()
        self.typer = LayoutTyper(self.keyboard)
        if self.keyboard.available():  # створити клавіатуру й мишу заздалегідь: інакше перше натискання чекає 0,7 с
            threading.Thread(target=self.keyboard.warm, daemon=True, name="keyboard").start()
            threading.Thread(target=self.mouse.warm, daemon=True, name="mouse").start()

    def warnings(self) -> list[str]:
        notes = []
        if not shutil.which("busctl"):
            notes.append("Не знайдено busctl (systemd): кнопки відтворення не працюватимуть.")
        if not self.keyboard.available():
            notes.append("Кнопки YouTube «на весь екран», «субтитри» і «швидкість» запрацюють після "
                         "install-linux.sh і повторного входу в систему.")
        return notes

    def action(self, name: str, times: int = 1) -> None:
        if name in ("media_play_pause", "media_next", "media_prev"):
            player = pick_player()
            if player:
                mpris_call(player, {"media_play_pause": "PlayPause", "media_next": "Next",
                                    "media_prev": "Previous"}[name])
            elif self.keyboard.available():
                self.keyboard.tap(MEDIA_KEYS[name])
            else:
                raise ControlError("Не бачу жодного плеєра. Увімкни відео в браузері.")
        elif name in ("vol_up", "vol_down", "vol_mute"):
            self._volume(name, times)
        elif name in ("yt_back", "yt_forward"):
            player = pick_player()
            if player and _is_browser(player) and mpris_prop(player, "CanSeek") is True:
                try:  # перемотка через MPRIS не потребує, щоб браузер був активним вікном
                    mpris_call(player, "Seek", "x", str(10_000_000 if name == "yt_forward" else -10_000_000))
                    return
                except ControlError:
                    pass
            self._youtube_key(name)
        elif name in YT_KEYS:
            self._youtube_key(name)
        elif name == "screen_off":
            self._screen_off()
        elif name == "screen_on":
            self._screen_on()
        elif name == "sleep_now":
            _later(1.0, lambda: run(["systemctl", "suspend"]))
        else:
            raise ControlError("Невідома дія")

    def open_url(self, url: str, video: bool = False, launched=None) -> dict:
        return open_url(url, video, launched)

    def media_playing(self) -> bool:
        """Чи щось зараз грає (будь-який плеєр MPRIS)."""
        return any(mpris_prop(p, "PlaybackStatus") == "Playing" for p in mpris_players())

    def pointer(self, ops: list[tuple]) -> None:
        """Тачпад на телефоні: рух курсора, кнопки, прокрутка."""
        self.mouse.run(ops)

    def keys(self, ops: list[tuple]) -> str:
        """Клавіатура на телефоні. Повертає літери, яких не вдалося набрати (немає в розкладках ПК)."""
        missing: list[str] = []
        for op in ops:
            if op[0] == "text":
                missing += self.typer.type(op[1])
            else:
                self.keyboard.press([MOD_CODES[m] for m in op[2]], KEY_CODES[op[1]], op[3])
        return "".join(dict.fromkeys(missing))

    def tab_key(self, name: str) -> None:
        """Клавіша YouTube в активну вкладку браузера — навіть коли в браузері ще нічого не грало (і плеєра
        MPRIS немає): так керуємо щойно надісланим відео."""
        if not self.keyboard.available():
            raise ControlError("немає доступу до віртуальної клавіатури")
        key, shift = YT_KEYS[name]
        self.keyboard.tap(key, shift=shift)

    def _youtube_key(self, name: str) -> None:
        if not any(_is_browser(p) for p in mpris_players()):
            raise ControlError("Не бачу відео в браузері. Відкрий YouTube і увімкни відео.")
        key, shift = YT_KEYS[name]
        self.keyboard.tap(key, shift=shift)

    def volume(self) -> dict | None:
        """Гучність основного виходу звуку: {"level": 0…100, "muted": так/ні}; None — не знаємо як дізнатись."""
        if shutil.which("wpctl"):
            out = run(["env", "LC_ALL=C", "wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
            m = re.search(r"Volume:\s*([\d.]+)", out)
            if m:
                return {"level": max(0, min(round(float(m.group(1)) * 100), 100)), "muted": "MUTED" in out}
        if shutil.which("pactl"):
            m = re.search(r"(\d+)%", run(["env", "LC_ALL=C", "pactl", "get-sink-volume", "@DEFAULT_SINK@"]))
            if m:
                mute = run(["env", "LC_ALL=C", "pactl", "get-sink-mute", "@DEFAULT_SINK@"])
                return {"level": min(int(m.group(1)), 100), "muted": "yes" in mute.lower()}
        return None

    def set_volume(self, level: int | None = None, muted: bool | None = None) -> None:
        if shutil.which("wpctl"):
            if level is not None:
                run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", f"{level / 100:.2f}"])
            if muted is not None:
                run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1" if muted else "0"])
        elif shutil.which("pactl"):
            if level is not None:
                run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{level}%"])
            if muted is not None:
                run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "1" if muted else "0"])
        else:
            raise ControlError("Гучність тут змінюється лише кнопками: не знайшов wpctl чи pactl.")

    def _volume(self, name: str, times: int) -> None:
        step = 2 * times
        if shutil.which("wpctl"):
            if name == "vol_mute":
                run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"])
                return
            arg = f"{step}%{'+' if name == 'vol_up' else '-'}"
            try:
                run(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", arg])
            except ControlError:  # старий wpctl без -l
                run(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", arg])
        elif shutil.which("pactl"):
            if name == "vol_mute":
                run(["pactl", "set-sink-mute", "@DEFAULT_SINK@", "toggle"])
            else:
                run(["pactl", "set-sink-volume", "@DEFAULT_SINK@", f"{'+' if name == 'vol_up' else '-'}{step}%"])
        else:
            for _ in range(times):
                self.keyboard.tap(MEDIA_KEYS[name])

    @staticmethod
    def _power_save(mode: int) -> None:
        run(["busctl", "--user", "set-property", "org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
             "org.gnome.Mutter.DisplayConfig", "PowerSaveMode", "i", str(mode)])

    def _screen_off(self) -> None:
        try:
            self._power_save(3)
        except ControlError:
            try:  # не GNOME: хоча б заставка (може заблокувати екран)
                run(["busctl", "--user", "call", "org.freedesktop.ScreenSaver", "/org/freedesktop/ScreenSaver",
                     "org.freedesktop.ScreenSaver", "SetActive", "b", "true"])
            except ControlError:
                raise ControlError("Не вдалося вимкнути екран: це працює в GNOME.") from None

    def _screen_on(self) -> None:
        try:
            self._power_save(0)
        except ControlError as e:
            log("Mutter:", e)
        run(["busctl", "--user", "call", "org.gnome.ScreenSaver", "/org/gnome/ScreenSaver",
             "org.gnome.ScreenSaver", "SetActive", "b", "false"], check=False)
