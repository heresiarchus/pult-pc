"""Вхід в акаунт LEDVANCE SMART+: звідти беремо список ламп і їхні локальні ключі.

Застосунок LEDVANCE SMART+ (WiFi) працює на хмарі Tuya. Ключ лампи потрібен один раз:
далі пульт керує лампою напряму в домашній мережі (tuya.py), без хмари. Пароль ніде не
зберігається.

Це неофіційний мобільний API (той самий, яким користується застосунок). Ідентифікатор і підпис
застосунку взято з відкритої інтеграції hass-ledvance для Home Assistant (MIT,
github.com/ksandig/hass-ledvance), звідти ж порядок запитів.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

CLIENT_ID = "fx3fvkvusmw45d7jn8xh"
SECRET = "A_armptsqyfpxa4ftvtc739ardncett3uy_cgqx3ku34mh5qdesd7fcaru3gx7tyurr"
USER_AGENT = "TY-UA=APP/Android/1.1.6/SDK/null"
DEVICE_ID = "5fe5abb36728cce7b9cd2185625edccbd6d9bd787e40"
REGIONS = {
    "EU": "https://a1.tuyaeu.com/api.json",
    "US": "https://a1.tuyaus.com/api.json",
}
# Україна — європейський дата-центр. Код країни, з яким пускає, у різних людей різний; пробуємо по черзі.
ATTEMPTS = (("EU", 380), ("EU", 49), ("US", 1))
SIGN_KEYS = {"a", "v", "lat", "lon", "lang", "deviceId", "imei", "imsi", "appVersion", "ttid", "isH5", "h5Token",
             "os", "clientId", "postData", "time", "requestId", "n4h5", "sid", "sp", "et"}
LIGHT_CODES = {"bright_value", "bright_value_v2", "colour_data", "colour_data_v2", "temp_value", "temp_value_v2",
               "work_mode"}


class LedvanceError(Exception):
    pass


class AuthError(LedvanceError):
    pass


class ApiError(LedvanceError):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def _mobile_hash(data: str) -> str:
    h = hashlib.md5(data.encode("utf-8")).hexdigest()
    return h[8:16] + h[0:8] + h[24:32] + h[16:24]


def sign(params: dict) -> str:
    parts = []
    for key in sorted(params):
        value = params[key]
        if key not in SIGN_KEYS or not str(value):
            continue
        parts.append(f"{key}={_mobile_hash(value) if key == 'postData' else value}")
    return hmac.new(SECRET.encode(), "||".join(parts).encode(), hashlib.sha256).hexdigest()


def encrypt_password(password: str, modulus: str, exponent: str) -> str:
    """Tuya шифрує md5 пароля «голим» RSA (без доповнення) — так і робимо, щоб сервер прийняв."""
    m = int.from_bytes(hashlib.md5(password.encode("utf-8")).hexdigest().encode(), "big")
    c = pow(m, int(exponent), int(modulus))
    return "0" * 64 + c.to_bytes((c.bit_length() + 7) // 8 or 1, "big").hex()


class Cloud:
    def __init__(self, endpoint: str, timeout: float = 15.0) -> None:
        self.endpoint = endpoint
        self.timeout = timeout
        self.sid: str | None = None

    def call(self, action: str, post_data: dict | None = None, extra: dict | None = None,
             auth: bool = True) -> dict | list:
        params = {
            "appVersion": "1.1.6", "appRnVersion": "5.14", "channel": "oem", "deviceId": DEVICE_ID,
            "platform": "Linux", "requestId": str(uuid.uuid4()), "lang": "en", "clientId": CLIENT_ID,
            "osSystem": "9", "os": "Android", "timeZoneId": "America/Sao_Paulo", "ttid": "sdk_tuya@" + CLIENT_ID,
            "et": "0.0.1", "v": "1.0", "sdkVersion": "3.10.0", "time": str(int(time.time())),
            "a": action, **(extra or {}),
        }
        if auth:
            if not self.sid:
                raise LedvanceError("Спершу треба увійти")
            params["sid"] = self.sid
        form = {}
        if post_data is not None:
            form["postData"] = json.dumps(post_data, separators=(",", ":"))
        params["sign"] = sign({**params, **form})
        url = self.endpoint + "?" + urllib.parse.urlencode(params)
        body = urllib.parse.urlencode(form).encode() if form else b""
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "User-Agent": USER_AGENT, "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                answer = json.loads(r.read(2_000_000).decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise LedvanceError(f"Сервер LEDVANCE відповів помилкою {e.code}") from e
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise LedvanceError(f"Немає зв'язку із сервером LEDVANCE: {reason}") from e
        except ValueError as e:
            raise LedvanceError("Незрозуміла відповідь сервера LEDVANCE") from e
        if not isinstance(answer, dict):
            raise LedvanceError("Незрозуміла відповідь сервера LEDVANCE")
        if answer.get("success"):
            return answer.get("result")
        code = str(answer.get("errorCode") or "UNKNOWN")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,79}", code):
            code = "UNKNOWN"
        msg = answer.get("errorMsg")
        raise ApiError(code, f"LEDVANCE: {msg}" if isinstance(msg, str) and msg else f"LEDVANCE: {code}")

    def login(self, email: str, password: str, country: int) -> None:
        token = self.call("tuya.m.user.email.token.create", {"countryCode": country, "email": email}, auth=False)
        if not isinstance(token, dict) or not {"publicKey", "exponent", "token"} <= set(token):
            raise LedvanceError("Незрозуміла відповідь сервера LEDVANCE")
        info = self.call("tuya.m.user.email.password.login", {
            "countryCode": str(country), "email": email, "ifencrypt": 1, "options": '{"group": 1}',
            "passwd": encrypt_password(password, token["publicKey"], token["exponent"]), "token": token["token"],
        }, auth=False)
        if not isinstance(info, dict) or not info.get("sid"):
            raise LedvanceError("Незрозуміла відповідь сервера LEDVANCE")
        self.sid = info["sid"]

    def devices(self) -> list[dict]:
        groups = self.call("tuya.m.location.list")
        found: dict[str, dict] = {}
        for group in groups if isinstance(groups, list) else []:
            gid = isinstance(group, dict) and (group.get("groupId") or group.get("locationId") or group.get("id"))
            if not gid:
                continue
            listed = self.call("tuya.m.my.group.device.list", extra={"gid": str(gid)})
            for dev in listed if isinstance(listed, list) else []:
                dev_id = isinstance(dev, dict) and dev.get("devId")
                if not dev_id or dev_id in found:
                    continue
                try:
                    raw = self.call("tuya.m.device.get", {"devId": dev_id})
                except ApiError:
                    raw = dev  # у списку теж є більшість полів
                if isinstance(raw, dict):
                    found[dev_id] = describe(raw)
        return list(found.values())


def describe(raw: dict) -> dict:
    schema = raw.get("schema") or []
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except ValueError:
            schema = []
    if not isinstance(schema, list):
        schema = []
    codes = {str(item.get("code")) for item in schema if isinstance(item, dict)}
    ip = raw.get("localIp") or raw.get("ip") or None
    return {
        "id": str(raw.get("devId") or ""),
        "name": str(raw.get("name") or "Лампа")[:40],
        "key": str(raw.get("localKey") or ""),
        "version": str(raw.get("pv") or "") or None,
        "product": str(raw.get("productId") or ""),
        "online": bool(raw.get("isOnline")),
        "ip": ip if isinstance(ip, str) else None,
        "schema": schema,
        "dps": {str(k): v for k, v in (raw.get("dps") or {}).items()} if isinstance(raw.get("dps"), dict) else {},
        "light": bool(codes & LIGHT_CODES) or any(c == "switch_led" for c in codes),
    }


def fetch_devices(email: str, password: str, regions: dict | None = None) -> list[dict]:
    """Увійти тим самим акаунтом, що в застосунку LEDVANCE SMART+, і забрати пристрої з ключами."""
    email = email.strip()
    if not email or "@" not in email or not password:
        raise AuthError("Введи пошту й пароль від застосунку LEDVANCE SMART+")
    regions = regions or ({"EU": os.environ["PULT_LEDVANCE_URL"]} if os.environ.get("PULT_LEDVANCE_URL") else REGIONS)
    last: Exception | None = None
    for region, country in ATTEMPTS:
        if region not in regions:
            continue
        cloud = Cloud(regions[region])
        try:
            cloud.login(email, password, country)
        except ApiError as e:
            last = e
            if e.code in ("USER_PASSWD_WRONG", "PASSWORD_WRONG"):
                raise AuthError("Неправильна пошта чи пароль від LEDVANCE SMART+") from e
            if "FREQUENTLY" in e.code:
                raise LedvanceError("LEDVANCE просить зачекати: забагато спроб. Спробуй за кілька хвилин.") from e
            continue  # акаунт в іншому регіоні — пробуємо далі
        return cloud.devices()
    if isinstance(last, ApiError) and "NOT_EXIST" in last.code:
        raise AuthError("Акаунт з такою поштою в LEDVANCE не знайдено") from last
    raise LedvanceError(str(last) if last else "Не вдалося увійти в LEDVANCE")
