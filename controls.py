"""Що саме вміє робити пульт: дії з клавішами, яскравість, сон.

Керування для Windows — у win.py, для Linux (GNOME) — у linux.py.
З ключем --demo (або на іншій системі) працює демо-режим: натискання лише пишуться в консоль.
"""
from __future__ import annotations

import re
import sys
import time

VERSION = "2.6.1"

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
    "yt_back", "yt_forward", "yt_fullscreen", "yt_captions", "yt_slower", "yt_faster",
    # екран і сон
    "screen_off", "screen_on", "sleep_now",
}


class ControlError(Exception):
    """Помилка, яку варто показати людині на телефоні."""


def log(*args) -> None:
    if sys.stderr is not None:
        print(time.strftime("%H:%M:%S"), *args, file=sys.stderr, flush=True)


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

    def thread_init(self) -> None:
        pass

    def warnings(self) -> list[str]:
        return []

    def monitors(self) -> list[dict]:
        time.sleep(0.05)
        return [dict(m) for m in self._monitors]

    def set_brightness(self, display: int | None, value: int) -> None:
        time.sleep(0.15)  # DDC/CI на справжньому моніторі теж не миттєвий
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
