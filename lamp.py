"""Розумні лампи (LEDVANCE SMART+ WiFi та інші на Tuya): стан і керування з телефона через ПК.

ПК говорить з лампою напряму в домашній мережі (tuya.py). Щоб знати ключ лампи, один раз
входимо в акаунт LEDVANCE (ledvance.py) або вводимо ключ вручну. Налаштування — у config.json.
"""
from __future__ import annotations

import colorsys
import ipaddress
import json
import re
import threading
import time

import tuya

DEFAULT_DP = {"switch": "20", "mode": "21", "bright": "22", "temp": "23", "colour": "24"}
LEGACY_DP = {"switch": "1", "mode": "2", "bright": "3", "temp": "4", "colour": "5"}
CODES = {
    "switch": ("switch_led",),
    "mode": ("work_mode",),
    "bright": ("bright_value_v2", "bright_value"),
    "temp": ("temp_value_v2", "temp_value"),
    "colour": ("colour_data_v2", "colour_data"),
}
IDLE_CLOSE = 12.0      # с: звільняємо з'єднання з лампою (до неї ходить і застосунок LEDVANCE)
FRESH = 4.0            # с: стан свіжий, перепитувати лампу не треба
WAIT = 5.0             # с: скільки телефон чекає на відповідь лампи
LOCATE_EVERY = 45.0    # с: як часто шукати лампу в мережі заново, якщо за старою адресою її нема
ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,40}$")


class LampError(Exception):
    pass


def _prop(item: dict) -> dict:
    p = item.get("property") or {}
    if isinstance(p, str):
        try:
            p = json.loads(p)
        except ValueError:
            p = {}
    return p if isinstance(p, dict) else {}


def profile_from_schema(schema: list) -> dict:
    """Номери й межі DPS з опису пристрою з хмари."""
    by_code = {str(i.get("code")): i for i in schema if isinstance(i, dict) and i.get("id") is not None}
    dp: dict = {}
    ranges: dict = {}
    modes: list = []
    v2 = True
    for name, codes in CODES.items():
        for code in codes:
            item = by_code.get(code)
            if item is None:
                continue
            dp[name] = str(item["id"])
            prop = _prop(item)
            if name in ("bright", "temp") and "max" in prop:
                try:
                    ranges[name] = [int(prop.get("min", 0)), int(prop["max"])]
                except (TypeError, ValueError):
                    pass
            if name == "mode":
                modes = [str(m) for m in prop.get("range", []) if isinstance(m, str)]
            if name == "colour":
                v2 = code.endswith("_v2") or int(item["id"]) >= 20
            break
    if "switch" not in dp:  # дивна лампа: вимикач з іншою назвою
        for code, item in by_code.items():
            if code.startswith("switch"):
                dp["switch"] = str(item["id"])
                break
    return {"dp": dp, "range": ranges, "colour_v2": v2, "modes": modes}


def profile_from_dps(dps: dict) -> dict:
    """Без опису з хмари: здогадуємося за тим, які DPS лампа повідомила."""
    if "20" in dps:
        dp = {k: v for k, v in DEFAULT_DP.items() if v in dps or k == "switch"}
        return {"dp": dp, "range": {"bright": [10, 1000], "temp": [0, 1000]}, "colour_v2": True, "modes": []}
    dp = {k: v for k, v in LEGACY_DP.items() if v in dps or k == "switch"}
    return {"dp": dp, "range": {"bright": [25, 255], "temp": [0, 255]}, "colour_v2": False, "modes": []}


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


class Lamp:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.dev: tuya.Device | None = None
        self.cond = threading.Condition()
        self.dps: dict = {}
        self.read_at = 0.0          # коли востаннє прочитали стан
        self.online: bool | None = None
        self.error: str | None = None
        self.pending: dict = {}     # що ще треба надіслати лампі
        self.want_read = False
        self.asked = 0              # номер останнього запиту
        self.done = 0               # номер запиту, який уже виконано
        self.failed_at = -1         # номер запиту, на якому сталася помилка
        self.located_at = 0.0
        self.lost = False           # лампа не відповіла: пошукати її в мережі (могла змінитися адреса)
        self.thread: threading.Thread | None = None

    # --- властивості з налаштувань
    @property
    def id(self) -> str:
        return self.cfg["id"]

    def dp(self, name: str) -> str | None:
        return (self.cfg.get("dp") or {}).get(name)

    def rng(self, name: str) -> tuple[int, int]:
        r = (self.cfg.get("range") or {}).get(name)
        if isinstance(r, list) and len(r) == 2 and r[1] > r[0]:
            return int(r[0]), int(r[1])
        return (10, 1000) if name == "bright" else (0, 1000)

    # --- перетворення значень
    def colour_get(self, dps: dict) -> tuple[int, int, int] | None:
        """(відтінок 0–360, насиченість 0–1000, яскравість 0–1000) з рядка кольору лампи."""
        raw = dps.get(self.dp("colour") or "")
        if not isinstance(raw, str):
            return None
        raw = raw.strip()
        try:
            if len(raw) == 12:
                h, s, v = int(raw[0:4], 16), int(raw[4:8], 16), int(raw[8:12], 16)
                return clamp(h, 0, 360), clamp(s, 0, 1000), clamp(v, 0, 1000)
            if len(raw) == 14:  # старий формат: rrggbb + hhhh + ss + vv (0–255)
                h, s, v = int(raw[6:10], 16), int(raw[10:12], 16), int(raw[12:14], 16)
                return clamp(h, 0, 360), round(s * 1000 / 255), round(v * 1000 / 255)
        except ValueError:
            return None
        return None

    def colour_make(self, h: int, s: int, v: int) -> str:
        h, s, v = clamp(int(h), 0, 360), clamp(int(s), 0, 1000), clamp(int(v), 0, 1000)
        raw = (self.dps.get(self.dp("colour") or "") or "")
        if self.cfg.get("colour_v2", True) and not (isinstance(raw, str) and len(raw) == 14):
            return f"{h:04x}{s:04x}{v:04x}"
        r, g, b = colorsys.hsv_to_rgb(h / 360, s / 1000, v / 1000)
        return "%02x%02x%02x%04x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255), h,
                                              round(s * 255 / 1000), round(v * 255 / 1000))

    def view(self, dps: dict | None = None) -> dict:
        """Стан для телефона."""
        d = dict(self.dps if dps is None else dps)
        d.update(self.pending)
        mode = d.get(self.dp("mode") or "", "white")
        colour = self.colour_get(d)
        has_colour = bool(self.dp("colour"))
        has_temp = bool(self.dp("temp"))
        out = {
            "id": self.id, "name": self.cfg.get("name") or "Лампа", "online": self.online, "error": self.error,
            "on": d.get(self.dp("switch") or "") if self.dp("switch") in d else None,
            "mode": mode if isinstance(mode, str) else "white",
            "has_colour": has_colour, "has_temp": has_temp,
            "brightness": None, "temp": None, "hue": None, "sat": None,
            "fresh": bool(self.read_at), "ip": self.cfg.get("ip"),
        }
        lo, hi = self.rng("bright")
        bright = d.get(self.dp("bright") or "")
        if isinstance(bright, int):
            out["white_brightness"] = clamp(round(bright * 100 / hi), 1, 100)
        if colour:
            out["hue"], out["sat"] = colour[0], round(colour[1] / 10)
            out["colour_brightness"] = clamp(round(colour[2] / 10), 1, 100)
        out["brightness"] = out.get("colour_brightness") if out["mode"] == "colour" else out.get("white_brightness")
        temp = d.get(self.dp("temp") or "")
        if isinstance(temp, int):
            tlo, thi = self.rng("temp")
            out["temp"] = clamp(round((temp - tlo) * 100 / (thi - tlo)), 0, 100)
        return out

    def changes(self, req: dict) -> dict:
        """Що надіслати лампі за запитом телефона: on, brightness (1–100), temp (0–100: тепле→холодне),
        hue (0–360), sat (0–100), mode (white|colour)."""
        cur = dict(self.dps)
        cur.update(self.pending)
        out: dict = {}
        sw, md, br, tp, cl = (self.dp(n) for n in ("switch", "mode", "bright", "temp", "colour"))
        mode = cur.get(md or "", "white")
        want_mode = req.get("mode") if req.get("mode") in ("white", "colour") else None
        if "temp" in req and tp:
            want_mode = "white"
            lo, hi = self.rng("temp")
            out[tp] = round(lo + (hi - lo) * clamp(float(req["temp"]), 0, 100) / 100)
        h_s = None
        if ("hue" in req or "sat" in req) and cl:
            want_mode = "colour"
            h0, s0, _ = self.colour_get(cur) or (0, 1000, 1000)
            h_s = (round(clamp(float(req.get("hue", h0)), 0, 360)),
                   round(clamp(float(req["sat"]), 0, 100) * 10) if "sat" in req else s0)
        target = want_mode or mode
        if want_mode and md and want_mode != mode:
            out[md] = want_mode
        if target == "colour" and cl and (h_s or "brightness" in req or want_mode == "colour"):
            h, s, v = self.colour_get(cur) or (0, 1000, 1000)
            if h_s:
                h, s = h_s
            if "brightness" in req:
                v = round(clamp(float(req["brightness"]), 1, 100) * 10)
            out[cl] = self.colour_make(h, s, max(v, 10))
        elif "brightness" in req and br:
            lo, hi = self.rng("bright")
            out[br] = clamp(round(clamp(float(req["brightness"]), 1, 100) * hi / 100), lo, hi)
        if sw:
            if "on" in req:
                out[sw] = bool(req["on"])
            elif out:
                out[sw] = True  # рухаєш повзунок — значить, світло потрібне
        # не надсилаємо того, що вже є
        return {k: v for k, v in out.items() if cur.get(k) != v or k in self.pending}


class LampService:
    def __init__(self, lamps: list, save, lan_ips) -> None:
        self.save_cb = save
        self.lan_ips = lan_ips
        self.lock = threading.Lock()
        self.locate_lock = threading.Lock()  # пошук у мережі займає UDP-порти — по одному
        self.lamps: dict[str, Lamp] = {}
        for cfg in lamps or []:
            if isinstance(cfg, dict) and valid_cfg(cfg):
                self.lamps[cfg["id"]] = Lamp(cfg)

    # --- налаштування
    def configs(self) -> list[dict]:
        return [lamp.cfg for lamp in self.lamps.values()]

    def save(self) -> None:
        try:
            self.save_cb(self.configs())
        except OSError as e:
            raise LampError(f"Не вдалося зберегти налаштування: {e}") from e

    # --- стан
    def states(self, wait: float = 0.0) -> list[dict]:
        """Стан усіх ламп. Застарілий — перепитуємо у фоні; wait — скільки чекати на свіжий."""
        lamps = list(self.lamps.values())
        targets = []
        for lamp in lamps:
            with lamp.cond:
                if time.monotonic() - lamp.read_at > FRESH and not lamp.want_read:
                    lamp.want_read = True
                    lamp.asked += 1
                    lamp.cond.notify_all()
                    self._ensure_worker(lamp)
                targets.append((lamp, lamp.asked))
        if wait > 0:
            end = time.monotonic() + wait
            for lamp, n in targets:
                with lamp.cond:
                    lamp.cond.wait_for(lambda: lamp.done >= n, timeout=max(0.0, end - time.monotonic()))
        views = []
        for lamp in lamps:
            with lamp.cond:
                views.append(lamp.view())
        return views

    def control(self, lamp_id: str, req: dict) -> dict:
        lamp = self.lamps.get(lamp_id)
        if lamp is None:
            raise LampError("Такої лампи вже немає в налаштуваннях")
        with lamp.cond:
            change = lamp.changes(req)
            if not change:
                return lamp.view()
            lamp.pending.update(change)
            lamp.asked += 1
            n = lamp.asked
            lamp.cond.notify_all()
            self._ensure_worker(lamp)
            lamp.cond.wait_for(lambda: lamp.done >= n, timeout=WAIT)
            if lamp.done < n:
                raise LampError("Лампа довго не відповідає. Вона ввімкнена вимикачем?")
            if lamp.failed_at >= n:
                raise LampError(lamp.error or "Лампа не відповідає")
            return lamp.view()

    # --- робота з лампою (окремий потік на кожну)
    def _ensure_worker(self, lamp: Lamp) -> None:
        if lamp.thread is None or not lamp.thread.is_alive():
            lamp.thread = threading.Thread(target=self._work, args=(lamp,), daemon=True, name="lamp-" + lamp.id)
            lamp.thread.start()

    def _device(self, lamp: Lamp) -> tuya.Device:
        cfg = lamp.cfg
        if lamp.dev is None or lamp.dev.ip != cfg.get("ip") or lamp.dev.version != cfg.get("version"):
            if lamp.dev:
                lamp.dev.close()
            if not cfg.get("ip"):
                self._locate(lamp)
            lamp.dev = tuya.Device(cfg["id"], cfg["key"], cfg["ip"], cfg.get("version") or "3.3", timeout=3.0)
            lamp.dev.dps_hint = [v for v in (cfg.get("dp") or DEFAULT_DP).values()]
        return lamp.dev

    def _locate(self, lamp: Lamp) -> None:
        """Знайти лампу в мережі (перший раз або коли роутер видав їй нову адресу)."""
        with self.locate_lock:
            lamp.located_at = time.monotonic()
            found = tuya.locate(lamp.id, lamp.cfg["key"], lamp.cfg.get("version"), self.lan_ips(), seconds=6)
        if not found:
            raise tuya.TuyaError("Лампу не знайдено в мережі. Вона ввімкнена вимикачем і підключена до тієї ж Wi-Fi?")
        changed = found["ip"] != lamp.cfg.get("ip") or found["version"] != lamp.cfg.get("version")
        lamp.cfg["ip"], lamp.cfg["version"] = found["ip"], found["version"]
        if changed:
            try:
                self.save()
            except LampError:
                pass

    def _relocate(self, lamp: Lamp) -> None:
        """Лампа не відповідає: у фоні шукаємо, чи не змінилася її адреса. Команди тим часом не чекають."""
        if not lamp.lost or time.monotonic() - lamp.located_at < LOCATE_EVERY or lamp.id not in self.lamps:
            return
        lamp.lost = False
        lamp.located_at = time.monotonic()

        def run() -> None:
            try:
                self._locate(lamp)
            except tuya.TuyaError:
                pass

        threading.Thread(target=run, daemon=True, name="lamp-find-" + lamp.id).start()

    def _work(self, lamp: Lamp) -> None:
        while True:
            self._relocate(lamp)
            with lamp.cond:
                if not lamp.pending and not lamp.want_read:
                    lamp.cond.wait(timeout=IDLE_CLOSE)
                    if not lamp.pending and not lamp.want_read:
                        if lamp.dev:
                            lamp.dev.close()  # нікому не потрібна — відпускаємо з'єднання
                        if lamp.id not in self.lamps:
                            return
                        continue
                send, lamp.pending = lamp.pending, {}
                read, lamp.want_read = lamp.want_read, False
                n = lamp.asked
            error = None
            got: dict = {}
            fresh = False
            try:
                got, fresh = self._talk(lamp, send, read)
            except (tuya.TuyaError, OSError, ValueError) as e:
                error = str(e) or type(e).__name__
                lamp.lost = not isinstance(e, tuya.TuyaKeyError)
            with lamp.cond:
                if error:
                    lamp.online = False
                    lamp.error = error
                    lamp.failed_at = n
                    if send:  # не вдалося — показуємо справжній стан, а не бажаний
                        lamp.read_at = 0.0
                else:
                    lamp.online, lamp.error = True, None
                    if fresh:
                        lamp.dps = got
                    else:
                        lamp.dps.update(send)
                        lamp.dps.update(got)
                    lamp.read_at = time.monotonic()
                lamp.done = max(lamp.done, n)
                lamp.cond.notify_all()

    def _talk(self, lamp: Lamp, send: dict, read: bool) -> tuple[dict, bool]:
        dev = self._device(lamp)
        try:
            if send:
                got = dev.set(send)
                if read and not lamp.read_at:
                    return dev.status(), True
                return got, False
            return dev.status(), True
        except tuya.TuyaKeyError as e:
            raise tuya.TuyaKeyError("Ключ лампи не підходить: її, мабуть, підключали заново. "
                                    "Підключи лампу в пульті ще раз.") from e

    # --- підключення
    def add(self, info: dict) -> dict:
        """Додати лампу з хмари чи введену вручну. Шукаємо її в мережі й читаємо стан."""
        name = " ".join(str(info.get("name") or "").split())[:40]
        if not name or re.fullmatch(r"[A-Z0-9_.+-]{8,}", name):  # у застосунку лишилася назва моделі
            taken = {lamp.cfg.get("name") for lid, lamp in self.lamps.items() if lid != info["id"]}
            name = next(n for n in ["Лампа"] + [f"Лампа {i}" for i in range(2, 99)] if n not in taken)
        cfg = {
            "id": info["id"], "name": name, "key": info["key"],
            "version": info.get("version") or None, "ip": None,
        }
        if not valid_cfg(cfg):
            raise LampError("Некоректні дані лампи")
        schema = info.get("schema") or []
        prof = profile_from_schema(schema) if schema else None
        ips = self.lan_ips()
        hint = info.get("ip")
        found = None
        if hint and _private(hint):
            found = _try(cfg, hint)
        if not found:
            with self.locate_lock:
                found = tuya.locate(cfg["id"], cfg["key"], cfg["version"], ips, seconds=6)
        if found:
            cfg["ip"], cfg["version"] = found["ip"], found["version"]
        dps: dict = {}
        if found:
            dev = tuya.Device(cfg["id"], cfg["key"], cfg["ip"], cfg["version"], timeout=3)
            try:
                dps = dev.status()
            except tuya.TuyaKeyError as e:
                raise LampError("Ключ не підходить до лампи. Перевір його (16 символів).") from e
            except tuya.TuyaError:
                dps = {}
            finally:
                dev.close()
        if not prof or not prof["dp"].get("switch"):
            prof = profile_from_dps(dps or info.get("dps") or {})
        cfg.update(prof)
        cfg["version"] = cfg["version"] or "3.3"
        with self.lock:
            old = self.lamps.get(cfg["id"])
            lamp = Lamp(cfg)
            if dps:
                lamp.dps, lamp.online, lamp.read_at = dps, True, time.monotonic()
            self.lamps[cfg["id"]] = lamp
            if old and old.dev:
                old.dev.close()
            self.save()
        view = lamp.view()
        view["found"] = bool(found)
        return view

    def remove(self, lamp_id: str) -> None:
        with self.lock:
            lamp = self.lamps.pop(lamp_id, None)
            if lamp is None:
                return
            with lamp.cond:
                lamp.cond.notify_all()
            self.save()

    def setup(self, data: dict) -> dict:
        """Запит телефона «Підключити лампу»."""
        action = data.get("action")
        if action == "remove":
            self.remove(str(data.get("id") or ""))
            return {"lamps": self.states()}
        if action == "rename":
            lamp = self.lamps.get(str(data.get("id") or ""))
            name = " ".join(str(data.get("name") or "").split())[:40]
            if lamp is None or not name:
                raise LampError("Немає такої лампи" if lamp is None else "Назва порожня")
            with self.lock:
                lamp.cfg["name"] = name
                self.save()
            return {"lamps": self.states()}
        if action == "manual":
            dev_id = str(data.get("id") or "").strip()
            key = str(data.get("key") or "").strip()
            ip = str(data.get("ip") or "").strip() or None
            if not ID_RE.match(dev_id):
                raise LampError("ID лампи — це латинські літери й цифри (20–22 символи)")
            if len(key) != 16:
                raise LampError("Локальний ключ має бути з 16 символів")
            if ip and not _private(ip):
                raise LampError("IP-адреса лампи має бути з домашньої мережі, як-от 192.168.1.23")
            lamp = self.add({"id": dev_id, "key": key, "ip": ip, "name": str(data.get("name") or "Лампа")})
            if not lamp["found"]:
                raise LampError("Лампу не знайдено в мережі: перевір, що вона ввімкнена, а ID і ключ правильні.")
            return {"added": [lamp], "lamps": self.states()}
        if action == "login":
            import ledvance

            try:
                devices = ledvance.fetch_devices(str(data.get("email") or ""), str(data.get("password") or ""))
            except ledvance.LedvanceError as e:
                raise LampError(str(e)) from e
            lights = [d for d in devices if d.get("light") and d.get("key") and d.get("id")]
            if not lights:
                raise LampError("В акаунті LEDVANCE не знайшлося ламп. Лампа додана саме в цей акаунт?")
            with self.locate_lock:  # одразу слухаємо оголошення всіх ламп
                heard = tuya.listen(6, self.lan_ips(), {d["id"] for d in lights})
            added, missing = [], []
            for d in lights:
                h = heard.get(d["id"])
                d = {**d, "ip": h["ip"] if h and h.get("ip") else d.get("ip"),
                     "version": str(h["version"]) if h and h.get("version") else d.get("version")}
                try:
                    view = self.add(d)
                except LampError as e:
                    missing.append(f"{d.get('name')}: {e}")
                    continue
                (added if view["found"] else missing).append(view if view["found"] else d.get("name"))
            return {"added": added, "missing": missing, "lamps": self.states()}
        raise LampError("Невідома дія")


def valid_cfg(cfg: dict) -> bool:
    return (isinstance(cfg.get("id"), str) and bool(ID_RE.match(cfg["id"]))
            and isinstance(cfg.get("key"), str) and len(cfg["key"]) == 16)


def _private(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.version == 4 and (a.is_private or a.is_loopback) and not a.is_unspecified


def _try(cfg: dict, ip: str) -> dict | None:
    for ver in ([cfg["version"]] if cfg.get("version") else ["3.3", "3.4", "3.5", "3.1"]):
        dev = tuya.Device(cfg["id"], cfg["key"], ip, ver, timeout=2.5)
        try:
            if dev.status():
                return {"ip": ip, "version": ver}
        except (tuya.TuyaError, OSError):
            continue
        finally:
            dev.close()
    return None
