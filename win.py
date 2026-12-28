"""Керування Windows через WinAPI (ctypes): клавіші, вікна, яскравість, екран, сон.

Лише стандартна бібліотека Python і системні DLL Windows, без сторонніх пакетів:
так пульт не блокує «Інтелектуальне керування програмами» (Smart App Control).
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import time
import winreg
from ctypes import wintypes

from controls import ControlError, PowerShell, PowerShellDown, log

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
dxva2 = ctypes.WinDLL("dxva2", use_last_error=True)

ULONG_PTR = ctypes.c_size_t
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                                     ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)


class PHYSICAL_MONITOR(ctypes.Structure):
    _fields_ = [("handle", wintypes.HANDLE), ("description", wintypes.WCHAR * 128)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


class DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32), ("DeviceString", wintypes.WCHAR * 128),
                ("StateFlags", wintypes.DWORD), ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128)]


def _sig(fn, restype, *argtypes):
    fn.restype = restype
    fn.argtypes = argtypes


_sig(user32.keybd_event, None, ctypes.c_ubyte, ctypes.c_ubyte, wintypes.DWORD, ULONG_PTR)
_sig(user32.mouse_event, None, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ULONG_PTR)
_sig(user32.MapVirtualKeyW, wintypes.UINT, wintypes.UINT, wintypes.UINT)
_sig(user32.EnumWindows, wintypes.BOOL, WNDENUMPROC, wintypes.LPARAM)
_sig(user32.GetWindowTextLengthW, ctypes.c_int, wintypes.HWND)
_sig(user32.GetWindowTextW, ctypes.c_int, wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
_sig(user32.IsWindowVisible, wintypes.BOOL, wintypes.HWND)
_sig(user32.IsIconic, wintypes.BOOL, wintypes.HWND)
_sig(user32.GetForegroundWindow, wintypes.HWND)
_sig(user32.SetForegroundWindow, wintypes.BOOL, wintypes.HWND)
_sig(user32.BringWindowToTop, wintypes.BOOL, wintypes.HWND)
_sig(user32.ShowWindow, wintypes.BOOL, wintypes.HWND, ctypes.c_int)
_sig(user32.GetWindowThreadProcessId, wintypes.DWORD, wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
_sig(user32.AttachThreadInput, wintypes.BOOL, wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
_sig(user32.PostMessageW, wintypes.BOOL, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_sig(kernel32.GetCurrentThreadId, wintypes.DWORD)
_sig(kernel32.SetThreadExecutionState, wintypes.DWORD, wintypes.DWORD)
_sig(kernel32.OpenProcess, wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_sig(kernel32.QueryFullProcessImageNameW, wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
     ctypes.POINTER(wintypes.DWORD))
_sig(kernel32.CloseHandle, wintypes.BOOL, wintypes.HANDLE)
_sig(powrprof.SetSuspendState, wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN, wintypes.BOOLEAN)
_sig(user32.EnumDisplayMonitors, wintypes.BOOL, wintypes.HDC, ctypes.POINTER(wintypes.RECT), MONITORENUMPROC,
     wintypes.LPARAM)
_sig(user32.GetMonitorInfoW, wintypes.BOOL, wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW))
_sig(user32.EnumDisplayDevicesW, wintypes.BOOL, wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(DISPLAY_DEVICEW),
     wintypes.DWORD)
_sig(dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR, wintypes.BOOL, wintypes.HMONITOR, ctypes.POINTER(wintypes.DWORD))
_sig(dxva2.GetPhysicalMonitorsFromHMONITOR, wintypes.BOOL, wintypes.HMONITOR, wintypes.DWORD,
     ctypes.POINTER(PHYSICAL_MONITOR))
_sig(dxva2.DestroyPhysicalMonitor, wintypes.BOOL, wintypes.HANDLE)
_sig(dxva2.GetVCPFeatureAndVCPFeatureReply, wintypes.BOOL, wintypes.HANDLE, ctypes.c_ubyte, ctypes.c_void_p,
     ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD))
_sig(dxva2.SetVCPFeature, wintypes.BOOL, wintypes.HANDLE, ctypes.c_ubyte, wintypes.DWORD)

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
VK_SHIFT = 0x10
VK_MENU = 0x12  # Alt
SW_RESTORE = 9
HWND_BROADCAST = 0xFFFF
WM_SYSCOMMAND = 0x0112
SC_MONITORPOWER = 0xF170
MOUSEEVENTF_MOVE = 0x0001
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ES_CONTINUOUS = 0x80000000
EDD_GET_DEVICE_INTERFACE_NAME = 0x00000001
VCP_BRIGHTNESS = 0x10
VCP_POWER = 0xD6  # режим живлення: 1 — увімкнено, 4 — сон (DPM off), 5 — вимкнено
CREATE_NO_WINDOW = 0x08000000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# Медіаклавіші й гучність (як на мультимедійній клавіатурі)
MEDIA_KEYS = {
    "media_play_pause": 0xB3,
    "media_next": 0xB0,
    "media_prev": 0xB1,
    "vol_up": 0xAF,
    "vol_down": 0xAE,
    "vol_mute": 0xAD,
}

# Гарячі клавіші YouTube: (віртуальна клавіша, з Shift?)
YT_KEYS = {
    "yt_back": (ord("J"), False),      # −10 с
    "yt_forward": (ord("L"), False),   # +10 с
    "yt_play": (ord("K"), False),      # пауза/відтворення саме в активній вкладці
    "yt_fullscreen": (ord("F"), False),
    "yt_captions": (ord("C"), False),
    "yt_slower": (0xBC, True),         # Shift + ,  →  «<»
    "yt_faster": (0xBE, True),         # Shift + .  →  «>»
    # лише для надісланого відео, що ще не грало (server.TAB_ACTIONS)
    "yt_next": (ord("N"), True),       # Shift + N — наступне відео
    "yt_prev": (ord("P"), True),       # Shift + P — попереднє (у списку)
}


def _key(vk: int, up: bool = False, extended: bool = False) -> None:
    scan = user32.MapVirtualKeyW(vk, 0) & 0xFF
    flags = (KEYEVENTF_EXTENDEDKEY if extended else 0) | (KEYEVENTF_KEYUP if up else 0)
    user32.keybd_event(vk, scan, flags, 0)


def tap(vk: int, extended: bool = False, shift: bool = False) -> None:
    if shift:
        _key(VK_SHIFT)
        time.sleep(0.01)
    _key(vk, extended=extended)
    time.sleep(0.01)
    _key(vk, up=True, extended=extended)
    if shift:
        time.sleep(0.01)
        _key(VK_SHIFT, up=True)


# ---------------------------------------------------------------- тачпад і клавіатура з телефона
# SendInput: текст набирається літерами Unicode (KEYEVENTF_UNICODE) — будь-якими, хоч яка розкладка на ПК.
# Розміри полів задано явно, як у Windows, тож структури однакові в 32- і 64-бітному Python.

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_int32), ("dy", ctypes.c_int32), ("mouseData", ctypes.c_uint32),
                ("dwFlags", ctypes.c_uint32), ("time", ctypes.c_uint32), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_uint16), ("wScan", ctypes.c_uint16), ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32), ("dwExtraInfo", ULONG_PTR)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("u", _INPUT_UNION)]


_sig(user32.SendInput, wintypes.UINT, wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
KEYEVENTF_UNICODE = 0x0004
MOUSE_FLAGS = {  # кнопка → (натиснути, відпустити)
    "left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040),
}
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
VK_NAMES = {
    "enter": 0x0D, "backspace": 0x08, "tab": 0x09, "esc": 0x1B, "space": 0x20, "pgup": 0x21, "pgdn": 0x22,
    "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "insert": 0x2D,
    "delete": 0x2E, "minus": 0xBD, "equal": 0xBB, **{f"f{i}": 0x6F + i for i in range(1, 13)},
    **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"},
}
VK_EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B}
VK_MODS = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10, "super": 0x5B}


def mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> INPUT:
    i = INPUT(type=INPUT_MOUSE)
    i.u.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
    return i


def key_input(vk: int, up: bool = False, scan: int | None = None, unicode: bool = False) -> INPUT:
    i = INPUT(type=INPUT_KEYBOARD)
    flags = (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_UNICODE if unicode else 0)
    if not unicode and vk in VK_EXTENDED:
        flags |= KEYEVENTF_EXTENDEDKEY
    i.u.ki = KEYBDINPUT(vk, scan if scan is not None else user32.MapVirtualKeyW(vk, 0) & 0xFF, flags, 0, 0)
    return i


def pointer_inputs(ops: list[tuple]) -> list[INPUT]:
    out = []
    for op in ops:
        if op[0] == "move":
            out.append(mouse_input(MOUSEEVENTF_MOVE, op[1], op[2]))
        elif op[0] == "scroll":  # коліщатко «від себе» — додатне; плавно, по 1/120 клацання
            if op[2]:
                out.append(mouse_input(MOUSEEVENTF_WHEEL, data=-op[2]))
            if op[1]:
                out.append(mouse_input(MOUSEEVENTF_HWHEEL, data=op[1]))
        else:
            down, up = MOUSE_FLAGS[op[1]]
            if op[2] in ("down", "click", "double"):
                out.append(mouse_input(down))
            if op[2] in ("up", "click", "double"):
                out.append(mouse_input(up))
            if op[2] == "double":
                out += [mouse_input(down), mouse_input(up)]
    return out


def text_inputs(text: str) -> list[INPUT]:
    out = []
    for ch in text:
        if ch in "\n\t":
            vk = 0x0D if ch == "\n" else 0x09
            out += [key_input(vk), key_input(vk, up=True)]
            continue
        units = ch.encode("utf-16-le")
        for k in range(0, len(units), 2):  # літера поза BMP (емодзі) — дві половинки UTF-16
            unit = int.from_bytes(units[k:k + 2], "little")
            out += [key_input(0, scan=unit, unicode=True), key_input(0, up=True, scan=unit, unicode=True)]
    return out


def combo_inputs(name: str, mods: tuple, times: int) -> list[INPUT]:
    vk = VK_NAMES[name]
    out = [key_input(VK_MODS[m]) for m in mods]
    for _ in range(times):
        out += [key_input(vk), key_input(vk, up=True)]
    out += [key_input(VK_MODS[m], up=True) for m in reversed(mods)]
    return out


def send_inputs(items: list[INPUT]) -> None:
    for k in range(0, len(items), 100):
        part = items[k:k + 100]
        arr = (INPUT * len(part))(*part)
        if user32.SendInput(len(part), arr, ctypes.sizeof(INPUT)) != len(part):
            raise ControlError("Windows не прийняв натискання. Буває, коли на ПК відкрито вікно, запущене від "
                               "імені адміністратора, або екран заблоковано.")


def _title(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _is_youtube(title: str) -> bool:
    return "YouTube" in title


def find_youtube_window():
    """Вікно браузера, в якому зараз активна вкладка YouTube (спершу — поточне вікно)."""
    fg = user32.GetForegroundWindow()
    if fg and _is_youtube(_title(fg)):
        return fg
    found = []

    def on_window(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd) and _is_youtube(_title(hwnd)):
            found.append(hwnd)
            return False  # перше знайдене — найближче до верху
        return True

    user32.EnumWindows(WNDENUMPROC(on_window), 0)
    return found[0] if found else None


# ---------------------------------------------------------------- посилання з телефона — у браузер

BROWSER_EXES = {"chrome.exe": "Chrome", "msedge.exe": "Edge", "firefox.exe": "Firefox", "brave.exe": "Brave",
                "opera.exe": "Opera", "vivaldi.exe": "Vivaldi", "librewolf.exe": "LibreWolf", "zen.exe": "Zen",
                "chromium.exe": "Chromium"}
OPEN_WAIT = 9.0  # с: стільки чекаємо, чи заграє надіслане відео


def _window_exe(hwnd) -> str | None:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        return buf.value if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else None
    finally:
        kernel32.CloseHandle(h)


def browser_windows() -> list[tuple]:
    """Видимі вікна браузерів: (вікно, exe, заголовок), як вони лежать — згори вниз."""
    found = []

    def on_window(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            title = _title(hwnd)
            exe = _window_exe(hwnd) if title else None
            if exe and os.path.basename(exe).lower() in BROWSER_EXES:
                found.append((hwnd, exe, title))
        return True

    user32.EnumWindows(WNDENUMPROC(on_window), 0)
    return found


def pick_browser(windows: list[tuple]):
    """Де відкривати посилання: спершу вікно з YouTube (активне — першим), далі — найвище вікно браузера."""
    fg = user32.GetForegroundWindow()
    return min(windows, key=lambda w: (not _is_youtube(w[2]), w[0] != fg), default=None)


# Системні медіасесії (SMTC, Windows 10 1809+): що зараз грає, пауза. Через запущену PowerShell 5.1:
# асинхронні виклики WinRT там чекаються через AsTask.
SMTC_INIT = (
    "if(-not $global:pultAwait){Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
    "$global:pultAwait=[System.WindowsRuntimeSystemExtensions].GetMethods()|?{$_.Name -eq 'AsTask' -and "
    "$_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'}|"
    "Select-Object -First 1};"
    "if(-not $global:pultMedia){$c=[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,"
    "Windows.Media.Control,ContentType=WindowsRuntime];"
    "$x=$global:pultAwait.MakeGenericMethod($c).Invoke($null,@($c::RequestAsync()));"
    "if(-not $x.Wait(3000)){throw 'SMTC'};$global:pultMedia=$x.Result};"
)
SMTC_PAUSE = SMTC_INIT + (
    "$n=0;foreach($s in $global:pultMedia.GetSessions()){if($s.GetPlaybackInfo().PlaybackStatus -eq 'Playing'){"
    "$global:pultAwait.MakeGenericMethod([bool]).Invoke($null,@($s.TryPauseAsync())).Wait(2000)|Out-Null;$n++}};$n"
)
SMTC_PLAYING = SMTC_INIT + (
    "@($global:pultMedia.GetSessions()|?{$_.GetPlaybackInfo().PlaybackStatus -eq 'Playing'}).Count"
)


# Гучність: Core Audio (IAudioEndpointVolume) через невеликий клас C#, який PowerShell компілює раз за запуск.
# Весь код в одному рядку: PowerShell отримує команди рядками. Порядок методів — як у таблиці методів COM.
AUDIO_CS = (
    "using System;using System.Runtime.InteropServices;"
    "[Guid(\"5CDF2C82-841E-4546-9722-0CF74078229A\"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]"
    "public interface IPultVolume{int f();int g();int h();int i();int SetMasterVolumeLevelScalar(float v,ref Guid c);"
    "int j();int GetMasterVolumeLevelScalar(out float v);int k();int l();int m();int n();"
    "int SetMute([MarshalAs(UnmanagedType.Bool)]bool v,ref Guid c);int GetMute([MarshalAs(UnmanagedType.Bool)]out bool v);}"
    "[Guid(\"D666063F-1587-4E43-81F1-B948E807363F\"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]"
    "public interface IPultDevice{int Activate(ref Guid id,int ctx,IntPtr p,out IPultVolume v);}"
    "[Guid(\"A95664D2-9614-4F35-A746-DE8DB63617E6\"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]"
    "public interface IPultDevices{int f();int GetDefaultAudioEndpoint(int flow,int role,out IPultDevice d);}"
    "[ComImport,Guid(\"BCDE0395-E52F-467C-8E3D-C4579291692E\")]class PultDevicesCo{}"
    "public static class PultAudio{"
    "static IPultVolume V(){IPultDevice d;"
    "Marshal.ThrowExceptionForHR(((IPultDevices)new PultDevicesCo()).GetDefaultAudioEndpoint(0,1,out d));"
    "IPultVolume v;Guid g=typeof(IPultVolume).GUID;Marshal.ThrowExceptionForHR(d.Activate(ref g,23,IntPtr.Zero,out v));"
    "return v;}"
    "public static string Get(){IPultVolume v=V();float l;bool m;"
    "Marshal.ThrowExceptionForHR(v.GetMasterVolumeLevelScalar(out l));Marshal.ThrowExceptionForHR(v.GetMute(out m));"
    "return ((int)Math.Round(l*100)).ToString()+(m?\" 1\":\" 0\");}"
    "public static void Level(int p){Guid c=Guid.Empty;Marshal.ThrowExceptionForHR(V().SetMasterVolumeLevelScalar(p/100f,ref c));}"
    "public static void Mute(bool on){Guid c=Guid.Empty;Marshal.ThrowExceptionForHR(V().SetMute(on,ref c));}}"
)
AUDIO_INIT = "if(-not ('PultAudio' -as [type])){Add-Type -TypeDefinition '" + AUDIO_CS + "'};"


def _smtc(command: str) -> int | None:
    try:
        out = _PS.run(command).strip()
    except ControlError as e:  # і PowerShellDown
        log("Медіасесії Windows:", e)
        return None
    return int(out) if out.isdigit() else None


def _wait_foreground(hwnd, timeout: float = 0.3) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if user32.GetForegroundWindow() == hwnd:
            return True
        time.sleep(0.02)
    return False


def focus(hwnd) -> bool:
    """Вивести вікно наперед. Windows цього не любить, тож пробуємо кількома способами."""
    if user32.GetForegroundWindow() == hwnd:
        return True
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    if user32.SetForegroundWindow(hwnd) and _wait_foreground(hwnd):
        return True

    fg = user32.GetForegroundWindow()
    fg_thread = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    me = kernel32.GetCurrentThreadId()
    if fg_thread and fg_thread != me:
        user32.AttachThreadInput(me, fg_thread, True)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            user32.AttachThreadInput(me, fg_thread, False)
        if _wait_foreground(hwnd):
            return True

    # Подвійне натискання Alt знімає блокування перемикання вікон і не відкриває меню.
    for _ in range(2):
        _key(VK_MENU)
        _key(VK_MENU, up=True)
    user32.SetForegroundWindow(hwnd)
    return _wait_foreground(hwnd)


def monitor_off() -> None:
    user32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, 2)


def monitor_on() -> None:
    kernel32.SetThreadExecutionState(ES_DISPLAY_REQUIRED)
    user32.mouse_event(MOUSEEVENTF_MOVE, 0, 1, 0, 0)
    user32.mouse_event(MOUSEEVENTF_MOVE, 0, ctypes.c_uint32(-1).value, 0, 0)
    user32.PostMessageW(HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, -1)


def suspend() -> None:
    # (не гібернація, force ігнорується, пробудження таймерами дозволене)
    if not powrprof.SetSuspendState(False, False, False):
        raise ControlError(f"Windows не дав приспати ПК (код {ctypes.get_last_error()})")


# ---------------------------------------------------------------- яскравість

def _hmonitors() -> list:
    found = []

    def on_monitor(hmon, _hdc, _rect, _lparam):
        found.append(hmon)
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(on_monitor), 0)
    return found


def _edid_name(edid: bytes) -> str | None:
    """Назва моделі з EDID: дескриптор 0xFC у одному з чотирьох 18-байтових блоків."""
    for offset in (54, 72, 90, 108):
        block = edid[offset:offset + 18]
        if len(block) == 18 and block[:3] == b"\0\0\0" and block[3] == 0xFC:
            return block[5:].split(b"\n")[0].decode("cp437", "ignore").strip() or None
    return None


def _monitor_name(hmon, index: int) -> str | None:
    info = MONITORINFOEXW()
    info.cbSize = ctypes.sizeof(info)
    if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
        return None
    dev = DISPLAY_DEVICEW()
    dev.cb = ctypes.sizeof(dev)
    if not user32.EnumDisplayDevicesW(info.szDevice, index, ctypes.byref(dev), EDD_GET_DEVICE_INTERFACE_NAME):
        return None
    # DeviceID: \\?\DISPLAY#DEL40F6#5&2a3b&0&UID4353#{...} → розділ реєстру з EDID цього монітора
    parts = dev.DeviceID.split("#")
    if len(parts) >= 3:
        key = rf"SYSTEM\CurrentControlSet\Enum\DISPLAY\{parts[1]}\{parts[2]}\Device Parameters"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as k:
                name = _edid_name(bytes(winreg.QueryValueEx(k, "EDID")[0]))
            if name:
                return name
        except OSError:
            pass
    text = dev.DeviceString.strip()
    return text if text and "PnP" not in text else None


def _powershell(command: str) -> subprocess.CompletedProcess:
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                          capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
                          creationflags=CREATE_NO_WINDOW)


_PS = PowerShell(flags=CREATE_NO_WINDOW)  # одна PowerShell на весь час: нова щоразу — це секунда
LAPTOP_GET = ("(Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightness -ErrorAction Stop "
              "| Select-Object -First 1).CurrentBrightness")


def _laptop_brightness() -> int | None:
    """Яскравість вбудованого екрана ноутбука (WMI). None — такого екрана немає."""
    try:
        out = _PS.run(LAPTOP_GET).strip()
    except PowerShellDown:
        try:
            out = _powershell(LAPTOP_GET).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
    except ControlError:
        return None
    return int(out) if out.isdigit() else None


def _laptop_set(value: int) -> None:
    """Яскравість екрана ноутбука. Об'єкт WMI тримаємо в запущеній PowerShell, тож крок — мілісекунди."""
    value = max(0, min(int(value), 100))
    cmd = ("if(-not $global:pultBM){$global:pultBM=Get-CimInstance -Namespace root/wmi "
           "-ClassName WmiMonitorBrightnessMethods -ErrorAction Stop | Select-Object -First 1};"
           "Invoke-CimMethod -InputObject $global:pultBM -MethodName WmiSetBrightness "
           f"-Arguments @{{Timeout=[uint32]0;Brightness=[byte]{value}}} -ErrorAction Stop | Out-Null")
    for attempt in range(2):
        try:
            _PS.run(cmd)
            return
        except PowerShellDown:
            break
        except ControlError:
            try:
                _PS.run("$global:pultBM=$null")  # об'єкт застарів (екрани перемикали) — візьмемо новий
            except ControlError:
                break
    if _powershell("Get-CimInstance -Namespace root/wmi -ClassName WmiMonitorBrightnessMethods | "
                   f"Invoke-CimMethod -MethodName WmiSetBrightness "
                   f"-Arguments @{{Timeout=[uint32]0; Brightness=[byte]{value}}} | Out-Null").returncode:
        raise ControlError("Не вдалося змінити яскравість екрана ноутбука")


class WinBrightness:
    """Зовнішні монітори — DDC/CI через системну dxva2.dll, екран ноутбука — WMI.

    Окремий монітор вимикається командою DDC/CI «режим живлення» (VCP D6): вікна лишаються на місці.
    Екран ноутбука так не вимкнути — тоді Windows перемикає показ «лише другий екран» (DisplaySwitch),
    як Win+P; так само, якщо зовнішній монітор команду ігнорує, а поруч є екран ноутбука.
    """

    def __init__(self) -> None:
        self._monitors: list[dict] = []
        self._visible: list[dict] = []  # те, що бачить телефон (індекси повзунків)
        self._listed_at = 0.0
        self._laptop: bool | None = None
        self._off: dict[str, dict] = {}  # ключ монітора → як його вимкнули
        self._last: dict[str, int] = {}  # остання відома яскравість

    def thread_init(self) -> None:
        pass

    def _release(self) -> None:
        for m in self._monitors:
            if m["kind"] == "ddc":
                dxva2.DestroyPhysicalMonitor(m["handle"])
        self._monitors = []

    def _enumerate(self) -> list[dict]:
        self._release()
        monitors = []
        names: dict[str, int] = {}
        for hmon in _hmonitors():
            count = wintypes.DWORD()
            if not dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(hmon, ctypes.byref(count)) or not count.value:
                continue
            physical = (PHYSICAL_MONITOR * count.value)()
            if not dxva2.GetPhysicalMonitorsFromHMONITOR(hmon, count.value, physical):
                continue
            for i, pm in enumerate(physical):
                name = _monitor_name(hmon, i) or pm.description.strip()
                if not name or "PnP" in name:
                    name = f"Монітор {len(monitors) + 1}"
                names[name] = names.get(name, 0) + 1
                monitors.append({"kind": "ddc", "handle": pm.handle, "name": name, "max": 100,
                                 "key": f"ddc:{name}:{names[name]}"})
        if self._laptop is None:
            self._laptop = _laptop_brightness() is not None
        if self._laptop:
            monitors.insert(0, {"kind": "laptop", "name": "Екран ноутбука", "key": "laptop"})
        self._monitors = monitors
        self._listed_at = time.monotonic()
        return monitors

    def _list(self) -> list[dict]:
        if not self._monitors or time.monotonic() - self._listed_at > 30:
            return self._enumerate()
        return self._monitors

    def _read(self, m: dict) -> int | None:
        if m["kind"] == "laptop":
            return _laptop_brightness()
        current, maximum = wintypes.DWORD(), wintypes.DWORD()
        for attempt in range(2):  # DDC/CI іноді не відповідає з першого разу
            if dxva2.GetVCPFeatureAndVCPFeatureReply(m["handle"], VCP_BRIGHTNESS, None,
                                                     ctypes.byref(current), ctypes.byref(maximum)):
                m["max"] = maximum.value or 100
                return round(current.value * 100 / m["max"])
            time.sleep(0.05)
        return None

    def monitors(self, between=None) -> list[dict]:
        listed = []
        for m in self._list():
            if between:
                between()  # нове значення з повзунка — не чекаючи кінця читання
            if m["key"] in self._off:  # вимкнений монітор не смикаємо
                listed.append((m, self._last.get(m["key"])))
                continue
            value = self._read(m)
            if value is not None:
                self._last[m["key"]] = value
            listed.append((m, value))
        if self._laptop:  # на ноутбуці вбудований екран DDC/CI не має — ховаємо його зайвий дубль
            listed = [(m, v) for m, v in listed if m["kind"] in ("laptop", "ghost") or v is not None
                      or m["key"] in self._off]
        present = {m["key"] for m, _ in listed}
        for key, st in self._off.items():  # вимкнений перемиканням екранів Windows уже не бачить
            if key not in present:
                listed.append(({"kind": "ghost", "name": st["name"], "key": key}, self._last.get(key)))
        self._visible = [m for m, _ in listed]
        return [{"index": i, "name": m["name"], "brightness": v, "power": True, "off": m["key"] in self._off}
                for i, (m, v) in enumerate(listed)]

    def set_brightness(self, display: int | None, value: int) -> None:
        visible = self._visible or self._list()
        targets = visible if display is None else visible[display:display + 1]
        current = {m["key"]: m for m in self._monitors}  # список могли щойно перечитати: беремо свіжі дескриптори
        for v in targets:
            m = current.get(v["key"])
            if m is None or m["key"] in self._off or m["kind"] == "ghost":
                continue
            if m["kind"] == "laptop":
                _laptop_set(value)
            elif not dxva2.SetVCPFeature(m["handle"], VCP_BRIGHTNESS, round(value * m["max"] / 100)):
                time.sleep(0.05)
                if not dxva2.SetVCPFeature(m["handle"], VCP_BRIGHTNESS, round(value * m["max"] / 100)):
                    raise ControlError(f"«{m['name']}» не відповідає. Увімкни DDC/CI в меню монітора.")

    # ------------------------------------------------ вимкнути / увімкнути окремий монітор

    def set_power(self, display: int, on: bool) -> None:
        if not self._visible:
            self.monitors()
        if not 0 <= display < len(self._visible):
            raise ControlError("Список моніторів змінився. Онови сторінку.")
        m = self._visible[display]
        if on:
            self._power_on(m, self._off.pop(m["key"], None))
        elif m["key"] not in self._off:
            self._off[m["key"]] = self._power_off(m)

    def power_restore(self) -> None:
        """Увімкнути все, що вимикали окремо (кнопка «Увімкнути» для всіх екранів)."""
        if not self._off:
            return
        self.monitors()
        for m in list(self._visible):
            st = self._off.pop(m["key"], None)
            if st:
                try:
                    self._power_on(m, st)
                except ControlError as e:
                    log(f"Не вдалося увімкнути «{m['name']}»:", e)

    def _others_on(self, m: dict) -> list[dict]:
        return [x for x in self._visible if x is not m and x["kind"] != "ghost" and x["key"] not in self._off]

    def _power_off(self, m: dict) -> dict:
        if m["kind"] == "laptop":
            if not self._others_on(m):
                raise ControlError("Екран ноутбука зараз єдиний увімкнений. Для нього є «Вимкнути екран».")
            _display_switch("/external")
            self._listed_at = 0.0
            log("Екран ноутбука вимкнено (Windows: лише другий екран)")
            return {"how": "switch", "name": m["name"]}
        if m["kind"] != "ddc":
            raise ControlError(f"«{m['name']}» уже вимкнено")
        sent = _set_vcp(m["handle"], VCP_POWER, 4)
        if sent:
            time.sleep(1.5)  # даємо монітору заснути, тоді перевіряємо
            if _get_vcp(m["handle"], VCP_POWER) != 1:
                log(f"«{m['name']}» вимкнено через DDC/CI")
                return {"how": "ddc", "name": m["name"]}
        log(f"«{m['name']}» не вимикається через DDC/CI")
        laptop = [x for x in self._visible if x["kind"] == "laptop" and x["key"] not in self._off]
        external = [x for x in self._visible if x["kind"] in ("ddc", "ghost")]
        if laptop and len(external) == 1:  # ноутбук + один монітор: Win+P «лише екран ПК»
            _display_switch("/internal")
            self._listed_at = 0.0
            log(f"«{m['name']}» вимкнено (Windows: лише екран ноутбука)")
            return {"how": "switch", "name": m["name"]}
        raise ControlError(f"«{m['name']}» не вимикається окремо: монітор не виконує команду DDC/CI. "
                           "Перевір, що DDC/CI увімкнено в меню монітора.")

    def _power_on(self, m: dict, state: dict | None) -> None:
        how = state["how"] if state else ""
        if how == "switch" or (not state and m["kind"] in ("laptop", "ghost")):
            _display_switch("/extend")
            self._listed_at = 0.0
        elif m["kind"] == "ddc":
            if not _set_vcp(m["handle"], VCP_POWER, 1):
                raise ControlError(f"«{m['name']}» не відповідає. Натисни кнопку живлення на моніторі.")
        elif m["kind"] == "ghost":
            raise ControlError(f"Windows більше не бачить «{m['name']}». Натисни кнопку живлення на моніторі.")
        log(f"«{m['name']}» увімкнено")


def _set_vcp(handle, code: int, value: int) -> bool:
    for attempt in range(2):  # DDC/CI іноді не відповідає з першого разу
        if dxva2.SetVCPFeature(handle, code, value):
            return True
        time.sleep(0.05)
    return False


def _get_vcp(handle, code: int) -> int | None:
    current, maximum = wintypes.DWORD(), wintypes.DWORD()
    for attempt in range(2):
        if dxva2.GetVCPFeatureAndVCPFeatureReply(handle, code, None, ctypes.byref(current), ctypes.byref(maximum)):
            return current.value
        time.sleep(0.05)
    return None


def _display_switch(mode: str) -> None:
    """Як Win+P: /internal — лише екран ПК, /external — лише другий екран, /extend — розширити."""
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "DisplaySwitch.exe")
    try:
        subprocess.run([exe, mode], capture_output=True, timeout=15, stdin=subprocess.DEVNULL,
                       creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        raise ControlError(f"Windows не перемкнув екрани: {e}") from None
    time.sleep(2.5)  # поки Windows перебудує розташування екранів


# ---------------------------------------------------------------- не засинати, поки є телефон

class KeepAwake:
    """Поки телефоном керують ПК (і ще трохи після), Windows не засинає за бездіяльністю,
    інакше пульт на телефоні раптом «не відповідає». Екран при цьому гасне як завжди.
    Стан діє для потоку, який його встановив, тому все робить окремий потік."""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._until = 0.0
        self._quiet_until = 0.0
        self._thread: threading.Thread | None = None

    def extend(self, seconds: float) -> None:
        with self._cv:
            if time.time() < self._quiet_until:  # щойно попросили приспати ПК — не заважаємо
                return
            self._until = max(self._until, time.time() + seconds)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="keep-awake", daemon=True)
                self._thread.start()
            self._cv.notify()

    def clear(self) -> None:
        with self._cv:
            self._until = 0.0
            self._quiet_until = time.time() + 30
            self._cv.notify()

    def _run(self) -> None:
        active = False
        with self._cv:
            while True:
                left = self._until - time.time()
                if left > 0 and not active:
                    active = bool(kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED))
                elif left <= 0 and active:
                    kernel32.SetThreadExecutionState(ES_CONTINUOUS)
                    active = False
                self._cv.wait(min(left, 60) if left > 0 else None)


# ---------------------------------------------------------------- допоміжне

def _later(seconds: float, fn) -> None:
    """Виконати трохи згодом, щоб телефон устиг отримати відповідь."""

    def run():
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            log("Помилка:", e)

    t = threading.Timer(seconds, run)
    t.daemon = True
    t.start()


class WindowsBackend(WinBrightness):
    name = "Windows"
    os_id = "windows"
    demo = False

    def __init__(self) -> None:
        super().__init__()
        self._input_lock = threading.Lock()  # щоб натискання з різних запитів не змішувались
        self._awake = KeepAwake()

    def keep_awake(self, seconds: float) -> None:
        self._awake.extend(seconds)

    def open_url(self, url: str, video: bool = False, launched=None) -> dict:
        """Посилання з телефона — новою вкладкою в браузері, де вже дивились YouTube (інакше — у браузері
        за замовчуванням). Відео, що грало, — на паузу; вікно браузера — наперед.
        launched(назва браузера) — щойно браузер запущено."""
        _smtc(SMTC_PAUSE)
        windows = browser_windows()
        before = {w[0]: w[2] for w in windows}
        target = pick_browser(windows)
        browser = exe = None
        if target:
            exe = target[1]
            try:
                subprocess.Popen([exe, url], close_fds=True)
                browser = BROWSER_EXES[os.path.basename(exe).lower()]
            except OSError as e:
                log("Не вдалося запустити браузер:", e)
                target = exe = None
        if not target:
            try:
                os.startfile(url)
            except OSError as e:
                raise ControlError("Не вдалося відкрити браузер на ПК.") from e
        log(f"Телефон надіслав посилання: відкриваю {url}" + (f" у {browser}" if browser else ""))
        if launched:
            launched(browser)
        # нова вкладка — там, де змінився заголовок вікна (Chrome відкриває її в останньому активному вікні)
        focused, playing = False, None
        end = time.monotonic() + OPEN_WAIT
        while time.monotonic() < end:
            time.sleep(0.4)
            if not focused:
                fresh = [w for w in browser_windows() if before.get(w[0]) != w[2] and exe in (None, w[1])]
                if fresh:
                    with self._input_lock:
                        focus(fresh[0][0])
                    focused = True
            if video:
                n = _smtc(SMTC_PLAYING)
                video = n is not None  # медіасесії недоступні — не знаємо, чи грає
                playing = bool(n)
            if focused and (not video or playing):
                break
        if not focused and target:
            with self._input_lock:
                focus(target[0])
        return {"browser": browser, "playing": playing if video else None}

    def warnings(self) -> list[str]:
        return []

    def volume(self) -> dict | None:
        """Гучність основного виходу звуку: {"level": 0…100, "muted": так/ні}."""
        out = _PS.run(AUDIO_INIT + "[PultAudio]::Get()", timeout=15).split()
        if len(out) != 2 or not out[0].isdigit():
            return None
        return {"level": max(0, min(int(out[0]), 100)), "muted": out[1] == "1"}

    def set_volume(self, level: int | None = None, muted: bool | None = None) -> None:
        if level is not None:
            _PS.run(AUDIO_INIT + f"[PultAudio]::Level({int(level)})", timeout=15)
        if muted is not None:
            _PS.run(AUDIO_INIT + f"[PultAudio]::Mute(${'true' if muted else 'false'})", timeout=15)

    def media_playing(self) -> bool:
        """Чи щось зараз грає (медіасесії Windows)."""
        return bool(_smtc(SMTC_PLAYING))

    def pointer(self, ops: list[tuple]) -> None:
        """Тачпад на телефоні: рух курсора, кнопки, прокрутка."""
        with self._input_lock:
            for k, op in enumerate(ops):
                if k and op[0] == "button" and op[2] == "double":
                    time.sleep(0.01)
                send_inputs(pointer_inputs([op]))

    def keys(self, ops: list[tuple]) -> str:
        """Клавіатура на телефоні: текст будь-якими літерами й поєднання клавіш."""
        with self._input_lock:
            for op in ops:
                send_inputs(text_inputs(op[1]) if op[0] == "text" else combo_inputs(op[1], op[2], op[3]))
        return ""

    def tab_key(self, name: str) -> None:
        """Клавіша YouTube у вікно браузера з YouTube (там активна вкладка з щойно надісланим відео)."""
        self.action(name)

    def action(self, name: str, times: int = 1) -> None:
        with self._input_lock:
            if name in MEDIA_KEYS:
                for i in range(times):
                    if i:
                        time.sleep(0.03)
                    tap(MEDIA_KEYS[name], extended=True)
                return

            if name in YT_KEYS:
                hwnd = find_youtube_window()
                if not hwnd:
                    raise ControlError("Не бачу YouTube. Відкрий його в браузері: вкладка з YouTube має бути активною.")
                if not focus(hwnd):
                    raise ControlError("Не вдалося перемкнутися на вікно з YouTube.")
                time.sleep(0.05)
                vk, shift = YT_KEYS[name]
                tap(vk, shift=shift)
                return

        if name == "screen_off":
            _later(0.3, monitor_off)
        elif name == "screen_on":
            monitor_on()
        elif name == "sleep_now":
            self._awake.clear()
            _later(1.0, suspend)
        else:
            raise ControlError("Невідома дія")
