"""Лампи й інші пристрої Tuya (зокрема LEDVANCE SMART+ WiFi) у домашній мережі, без хмари.

Протокол локального керування Tuya версій 3.1, 3.3, 3.4 і 3.5: TCP-порт 6668, повідомлення
шифруються «локальним ключем» пристрою (його дає хмара, див. ledvance.py). Шифрування AES
написане тут же на чистому Python, тож нічого встановлювати не треба; якщо є бібліотека
cryptography, беремо її (швидше).

Будову повідомлень звірено з бібліотекою tinytuya (MIT): тести перевіряють цей модуль
проти неї.
"""
from __future__ import annotations

import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import select
import socket
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor

# ---------------------------------------------------------------- AES-128 (ECB і GCM)


def _xtime(a: int) -> int:
    a <<= 1
    return (a ^ 0x11B) if a & 0x100 else a


def _gmul8(a: int, b: int) -> int:
    r = 0
    while b:
        if b & 1:
            r ^= a
        a = _xtime(a)
        b >>= 1
    return r


def _tables():
    sbox = [0] * 256
    inv = [0] * 256
    # S-блок: обернений елемент у GF(2^8) і афінне перетворення
    for x in range(256):
        y = 0
        if x:
            y = next(c for c in range(1, 256) if _gmul8(x, c) == 1)
        s = y
        for shift in (1, 2, 3, 4):
            s ^= ((y << shift) | (y >> (8 - shift))) & 0xFF
        s ^= 0x63
        sbox[x] = s
        inv[s] = x
    te = [[0] * 256 for _ in range(4)]
    td = [[0] * 256 for _ in range(4)]
    for x in range(256):
        s = sbox[x]
        w = (_gmul8(s, 2) << 24) | (s << 16) | (s << 8) | _gmul8(s, 3)
        i = inv[x]
        v = (_gmul8(i, 14) << 24) | (_gmul8(i, 9) << 16) | (_gmul8(i, 13) << 8) | _gmul8(i, 11)
        for r in range(4):
            te[r][x] = w
            td[r][x] = v
            w = ((w >> 8) | (w << 24)) & 0xFFFFFFFF
            v = ((v >> 8) | (v << 24)) & 0xFFFFFFFF
    return sbox, inv, te, td


_SBOX, _INV, _TE, _TD = _tables()


class _PyAES:
    """AES-128 одного блока (16 байтів). Повільно, але повідомлення лампи крихітні."""

    def __init__(self, key: bytes) -> None:
        if len(key) != 16:
            raise ValueError("Ключ AES має бути 16 байтів")
        s = _SBOX
        w = [int.from_bytes(key[i:i + 4], "big") for i in range(0, 16, 4)]
        rcon = 1
        for i in range(4, 44):
            t = w[i - 1]
            if i % 4 == 0:
                t = ((s[(t >> 16) & 255] << 24) | (s[(t >> 8) & 255] << 16) | (s[t & 255] << 8) | s[t >> 24]) \
                    ^ (rcon << 24)
                rcon = _xtime(rcon)
            w.append(w[i - 4] ^ t)
        self.ek = w
        d0, d1, d2, d3 = _TD
        dk = []
        for r in range(10, -1, -1):
            for c in range(4):
                v = w[4 * r + c]
                if 0 < r < 10:
                    v = d0[s[v >> 24]] ^ d1[s[(v >> 16) & 255]] ^ d2[s[(v >> 8) & 255]] ^ d3[s[v & 255]]
                dk.append(v)
        self.dk = dk

    def encrypt_block(self, block: bytes) -> bytes:
        k = self.ek
        t0, t1, t2, t3 = _TE
        s = _SBOX
        a, b, c, d = (int.from_bytes(block[i:i + 4], "big") ^ k[i // 4] for i in range(0, 16, 4))
        for r in range(1, 10):
            o = 4 * r
            a, b, c, d = (
                t0[a >> 24] ^ t1[(b >> 16) & 255] ^ t2[(c >> 8) & 255] ^ t3[d & 255] ^ k[o],
                t0[b >> 24] ^ t1[(c >> 16) & 255] ^ t2[(d >> 8) & 255] ^ t3[a & 255] ^ k[o + 1],
                t0[c >> 24] ^ t1[(d >> 16) & 255] ^ t2[(a >> 8) & 255] ^ t3[b & 255] ^ k[o + 2],
                t0[d >> 24] ^ t1[(a >> 16) & 255] ^ t2[(b >> 8) & 255] ^ t3[c & 255] ^ k[o + 3],
            )
        out = (
            ((s[a >> 24] << 24) | (s[(b >> 16) & 255] << 16) | (s[(c >> 8) & 255] << 8) | s[d & 255]) ^ k[40],
            ((s[b >> 24] << 24) | (s[(c >> 16) & 255] << 16) | (s[(d >> 8) & 255] << 8) | s[a & 255]) ^ k[41],
            ((s[c >> 24] << 24) | (s[(d >> 16) & 255] << 16) | (s[(a >> 8) & 255] << 8) | s[b & 255]) ^ k[42],
            ((s[d >> 24] << 24) | (s[(a >> 16) & 255] << 16) | (s[(b >> 8) & 255] << 8) | s[c & 255]) ^ k[43],
        )
        return b"".join(x.to_bytes(4, "big") for x in out)

    def decrypt_block(self, block: bytes) -> bytes:
        k = self.dk
        t0, t1, t2, t3 = _TD
        s = _INV
        a, b, c, d = (int.from_bytes(block[i:i + 4], "big") ^ k[i // 4] for i in range(0, 16, 4))
        for r in range(1, 10):
            o = 4 * r
            a, b, c, d = (
                t0[a >> 24] ^ t1[(d >> 16) & 255] ^ t2[(c >> 8) & 255] ^ t3[b & 255] ^ k[o],
                t0[b >> 24] ^ t1[(a >> 16) & 255] ^ t2[(d >> 8) & 255] ^ t3[c & 255] ^ k[o + 1],
                t0[c >> 24] ^ t1[(b >> 16) & 255] ^ t2[(a >> 8) & 255] ^ t3[d & 255] ^ k[o + 2],
                t0[d >> 24] ^ t1[(c >> 16) & 255] ^ t2[(b >> 8) & 255] ^ t3[a & 255] ^ k[o + 3],
            )
        out = (
            ((s[a >> 24] << 24) | (s[(d >> 16) & 255] << 16) | (s[(c >> 8) & 255] << 8) | s[b & 255]) ^ k[40],
            ((s[b >> 24] << 24) | (s[(a >> 16) & 255] << 16) | (s[(d >> 8) & 255] << 8) | s[c & 255]) ^ k[41],
            ((s[c >> 24] << 24) | (s[(b >> 16) & 255] << 16) | (s[(a >> 8) & 255] << 8) | s[d & 255]) ^ k[42],
            ((s[d >> 24] << 24) | (s[(c >> 16) & 255] << 16) | (s[(b >> 8) & 255] << 8) | s[a & 255]) ^ k[43],
        )
        return b"".join(x.to_bytes(4, "big") for x in out)


try:  # швидка бібліотека, якщо встановлена (на Linux часто є python3-cryptography)
    from cryptography.hazmat.primitives.ciphers import Cipher as _Cipher
    from cryptography.hazmat.primitives.ciphers import algorithms as _alg
    from cryptography.hazmat.primitives.ciphers import modes as _modes
except Exception:  # noqa: BLE001
    _Cipher = None
USE_FAST = _Cipher is not None


def _pad(data: bytes) -> bytes:
    n = 16 - len(data) % 16
    return data + bytes([n]) * n


def _unpad(data: bytes) -> bytes:
    if not data:
        raise ValueError("Порожні дані")
    n = data[-1]
    if not 1 <= n <= 16 or len(data) < n:
        raise ValueError("Неправильне доповнення: мабуть, не той ключ")
    return data[:-n]


def ecb_encrypt(key: bytes, data: bytes, pad: bool = True) -> bytes:
    if pad:
        data = _pad(data)
    if len(data) % 16:
        raise ValueError("Довжина не кратна 16")
    if USE_FAST:
        enc = _Cipher(_alg.AES(key), _modes.ECB()).encryptor()
        return enc.update(data) + enc.finalize()
    aes = _PyAES(key)
    return b"".join(aes.encrypt_block(data[i:i + 16]) for i in range(0, len(data), 16))


def ecb_decrypt(key: bytes, data: bytes, unpad: bool = True) -> bytes:
    if not data or len(data) % 16:
        raise ValueError("Довжина не кратна 16: мабуть, не той ключ чи версія")
    if USE_FAST:
        dec = _Cipher(_alg.AES(key), _modes.ECB()).decryptor()
        out = dec.update(data) + dec.finalize()
    else:
        aes = _PyAES(key)
        out = b"".join(aes.decrypt_block(data[i:i + 16]) for i in range(0, len(data), 16))
    return _unpad(out) if unpad else out


def _ghash(h: int, aad: bytes, data: bytes) -> int:
    def blocks(b: bytes):
        for i in range(0, len(b), 16):
            yield int.from_bytes(b[i:i + 16].ljust(16, b"\0"), "big")

    def mul(x: int) -> int:  # x·H у GF(2^128)
        z, v = 0, h
        for i in range(127, -1, -1):
            if (x >> i) & 1:
                z ^= v
            v = (v >> 1) ^ (0xE1 << 120) if v & 1 else v >> 1
        return z

    y = 0
    for blk in blocks(aad):
        y = mul(y ^ blk)
    for blk in blocks(data):
        y = mul(y ^ blk)
    return mul(y ^ ((len(aad) * 8) << 64 | (len(data) * 8)))


def _ctr(aes: _PyAES, j0: bytes, data: bytes) -> bytes:
    counter = int.from_bytes(j0[12:], "big")
    out = bytearray()
    for i in range(0, len(data), 16):
        counter = (counter + 1) & 0xFFFFFFFF
        stream = aes.encrypt_block(j0[:12] + counter.to_bytes(4, "big"))
        out += bytes(x ^ y for x, y in zip(data[i:i + 16], stream))
    return bytes(out)


def gcm_encrypt(key: bytes, iv: bytes, data: bytes, aad: bytes = b"") -> tuple[bytes, bytes]:
    """Повертає (шифротекст, тег 16 байтів). iv — 12 байтів."""
    if USE_FAST:
        enc = _Cipher(_alg.AES(key), _modes.GCM(iv)).encryptor()
        if aad:
            enc.authenticate_additional_data(aad)
        out = enc.update(data) + enc.finalize()
        return out, enc.tag
    aes = _PyAES(key)
    j0 = iv + b"\0\0\0\1"
    out = _ctr(aes, j0, data)
    h = int.from_bytes(aes.encrypt_block(bytes(16)), "big")
    s = _ghash(h, aad, out)
    tag = (s ^ int.from_bytes(aes.encrypt_block(j0), "big")).to_bytes(16, "big")
    return out, tag


def gcm_decrypt(key: bytes, iv: bytes, data: bytes, aad: bytes, tag: bytes) -> bytes:
    if USE_FAST:
        try:
            dec = _Cipher(_alg.AES(key), _modes.GCM(iv, tag)).decryptor()
            if aad:
                dec.authenticate_additional_data(aad)
            return dec.update(data) + dec.finalize()
        except Exception as e:  # noqa: BLE001  InvalidTag
            raise ValueError("Не той ключ: повідомлення не розшифровується") from e
    aes = _PyAES(key)
    j0 = iv + b"\0\0\0\1"
    h = int.from_bytes(aes.encrypt_block(bytes(16)), "big")
    s = _ghash(h, aad, data)
    want = (s ^ int.from_bytes(aes.encrypt_block(j0), "big")).to_bytes(16, "big")
    if not hmac.compare_digest(want, tag):
        raise ValueError("Не той ключ: повідомлення не розшифровується")
    return _ctr(aes, j0, data)


# ---------------------------------------------------------------- повідомлення

PREFIX_55AA = 0x000055AA
SUFFIX_55AA = 0x0000AA55
PREFIX_6699 = 0x00006699
SUFFIX_6699 = 0x00009966
PREFIX_55AA_BIN = b"\x00\x00U\xaa"
PREFIX_6699_BIN = b"\x00\x00\x66\x99"

SESS_KEY_NEG_START, SESS_KEY_NEG_RESP, SESS_KEY_NEG_FINISH = 3, 4, 5
CONTROL, STATUS, HEART_BEAT, DP_QUERY, CONTROL_NEW, DP_QUERY_NEW = 7, 8, 9, 10, 13, 16
REQ_DEVINFO = 0x25
NO_HEADER_CMDS = {DP_QUERY, DP_QUERY_NEW, 18, HEART_BEAT, SESS_KEY_NEG_START, SESS_KEY_NEG_RESP,
                  SESS_KEY_NEG_FINISH, 0x40}
MAX_PAYLOAD = 4096
UDP_KEY = hashlib.md5(b"yGAdlopoPVldABfn").digest()  # спільний для всіх пристроїв Tuya ключ оголошень
PORT = 6668
VERSIONS = ("3.1", "3.3", "3.4", "3.5")


class TuyaError(Exception):
    pass


class TuyaKeyError(TuyaError):
    """Ключ чи версія протоколу не ті (повторювати немає сенсу)."""


class Message:
    __slots__ = ("seqno", "cmd", "retcode", "payload")

    def __init__(self, seqno: int, cmd: int, retcode: int | None, payload: bytes) -> None:
        self.seqno, self.cmd, self.retcode, self.payload = seqno, cmd, retcode, payload

    def __repr__(self) -> str:
        return f"Message(cmd={self.cmd}, retcode={self.retcode}, payload={self.payload[:60]!r})"


def pack(seqno: int, cmd: int, payload: bytes, key: bytes | None = None, v35: bool = False,
         retcode: int | None = None, iv: bytes | None = None) -> bytes:
    """Кадр 55AA (з CRC32 або HMAC-SHA256, якщо дано key) чи 6699 (AES-GCM, для 3.5)."""
    if v35:
        if key is None:
            raise ValueError("Для 3.5 потрібен ключ")
        raw = (struct.pack(">I", retcode) if retcode is not None else b"") + payload
        length = 12 + len(raw) + 16
        header = struct.pack(">IHIII", PREFIX_6699, 0, seqno, cmd, length)
        iv = iv or os.urandom(12)
        enc, tag = gcm_encrypt(key, iv, raw, header[4:])
        return header + iv + enc + tag + struct.pack(">I", SUFFIX_6699)
    body = (struct.pack(">I", retcode) if retcode is not None else b"") + payload
    length = len(body) + (32 if key else 4) + 4
    data = struct.pack(">4I", PREFIX_55AA, seqno, cmd, length) + body
    if key:
        data += hmac.new(key, data, hashlib.sha256).digest()
    else:
        data += struct.pack(">I", binascii.crc32(data) & 0xFFFFFFFF)
    return data + struct.pack(">I", SUFFIX_55AA)


def frame_length(head: bytes) -> int:
    """Повна довжина кадру за першими 18 байтами (або 16 для 55AA)."""
    if head[:4] == PREFIX_6699_BIN:
        _, _, _, _, length = struct.unpack(">IHIII", head[:18])
        total = 18 + length + 4
    elif head[:4] == PREFIX_55AA_BIN:
        _, _, _, length = struct.unpack(">4I", head[:16])
        total = 16 + length
    else:
        raise TuyaError("Невідомий початок повідомлення")
    if length > MAX_PAYLOAD or length < 8:
        raise TuyaError("Пошкоджене повідомлення")
    return total


def unpack(data: bytes, key: bytes | None = None, retcode: bool | None = True, check: bool = True) -> Message:
    """Розібрати кадр від пристрою. retcode=None: визначити, чи є 4 байти коду відповіді (UDP).
    check=False: не перевіряти CRC (оголошення в мережі, як і tinytuya)."""
    if data[:4] == PREFIX_6699_BIN:
        if key is None:
            raise TuyaError("Для 3.5 потрібен ключ")
        _, _, seqno, cmd, length = struct.unpack(">IHIII", data[:18])
        body = data[18:18 + length]
        iv, enc, tag = body[:12], body[12:-16], body[-16:]
        try:
            raw = gcm_decrypt(key, iv, enc, data[4:18], tag)
        except ValueError as e:
            raise TuyaKeyError(str(e)) from e
        code = None
        if retcode or (retcode is None and raw[:1] != b"{" and raw[4:5] == b"{"):
            if len(raw) >= 4:
                code, raw = struct.unpack(">I", raw[:4])[0], raw[4:]
        return Message(seqno, cmd, code, raw)
    if data[:4] != PREFIX_55AA_BIN:
        raise TuyaError("Невідомий початок повідомлення")
    _, seqno, cmd, length = struct.unpack(">4I", data[:16])
    end = 16 + length
    tail = 36 if key else 8
    if len(data) < end or length < tail:
        raise TuyaError("Неповне повідомлення")
    signed, check = data[:end - tail], data[end - tail:end - 4]
    if key:
        good = hmac.compare_digest(hmac.new(key, signed, hashlib.sha256).digest(), check)
    else:
        good = struct.unpack(">I", check)[0] == binascii.crc32(signed) & 0xFFFFFFFF
    if not good and check:
        raise TuyaKeyError("Контрольна сума не збігається: мабуть, не той ключ чи версія")
    body = data[16:end - tail]
    code = None
    if retcode and len(body) >= 4:
        code, body = struct.unpack(">I", body[:4])[0], body[4:]
    return Message(seqno, cmd, code, body)


# ---------------------------------------------------------------- пристрій


class Device:
    """Один пристрій Tuya. З'єднання тримаємо відкритим, доки ним користуються (close() — закрити).
    Методи не потокобезпечні: викликати з одного потоку або під власним замком."""

    def __init__(self, dev_id: str, local_key: str, ip: str, version: str = "3.3", port: int = PORT,
                 timeout: float = 4.0) -> None:
        self.id = dev_id
        self.real_key = local_key.encode("latin1")
        if len(self.real_key) != 16:
            raise TuyaError("Локальний ключ має бути з 16 символів")
        self.ip = ip
        self.port = port
        self.version = str(version)
        if self.version not in VERSIONS:
            raise TuyaError(f"Версія протоколу {version} не підтримується")
        self.timeout = timeout
        self.sock: socket.socket | None = None
        self.key = self.real_key
        self.seqno = 1
        self.device22 = len(dev_id) == 22
        self.dps_hint: list[str] = []  # які DPS просити в device22
        self.last_used = 0.0
        self.pushed: dict = {}  # що пристрій повідомив сам, між нашими запитами

    @property
    def v(self) -> float:
        return float(self.version)

    # --- з'єднання
    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None
        self.key = self.real_key

    def _connect(self) -> None:
        self.close()
        try:
            sock = socket.create_connection((self.ip, self.port), timeout=self.timeout)
        except OSError as e:
            raise TuyaError(f"Лампа не відповідає ({self.ip})") from e
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(self.timeout)
        self.sock = sock
        if self.v >= 3.4:
            try:
                self._negotiate()
            except Exception:
                self.close()
                raise

    def _negotiate(self) -> None:
        """Сесійний ключ для 3.4/3.5: обмін випадковими числами, підписаними локальним ключем."""
        self.key = self.real_key
        local = os.urandom(16)
        self._send(SESS_KEY_NEG_START, local)
        deadline = time.monotonic() + self.timeout
        while True:
            msg = self._recv(deadline)
            if msg.cmd == SESS_KEY_NEG_RESP:
                break
        payload = msg.payload
        if self.v < 3.5:
            try:
                payload = ecb_decrypt(self.real_key, payload)
            except ValueError as e:
                raise TuyaKeyError("Ключ лампи не підходить") from e
        if len(payload) < 48:
            raise TuyaKeyError("Ключ лампи не підходить")
        remote = payload[:16]
        if not hmac.compare_digest(payload[16:48], hmac.new(self.real_key, local, hashlib.sha256).digest()):
            raise TuyaKeyError("Ключ лампи не підходить")
        self._send(SESS_KEY_NEG_FINISH, hmac.new(self.real_key, remote, hashlib.sha256).digest())
        mixed = bytes(a ^ b for a, b in zip(local, remote))
        if self.v < 3.5:
            self.key = ecb_encrypt(self.real_key, mixed, pad=False)
        else:
            self.key = gcm_encrypt(self.real_key, local[:12], mixed)[0]

    # --- кадри
    def _send(self, cmd: int, payload: bytes) -> None:
        header = self.version.encode() + bytes(12)
        v = self.v
        if v >= 3.5:
            if cmd not in NO_HEADER_CMDS:
                payload = header + payload
            data = pack(self.seqno, cmd, payload, key=self.key, v35=True)
        elif v >= 3.4:
            if cmd not in NO_HEADER_CMDS:
                payload = header + payload
            data = pack(self.seqno, cmd, ecb_encrypt(self.key, payload), key=self.key)
        elif v >= 3.2:
            payload = ecb_encrypt(self.key, payload)
            if cmd not in NO_HEADER_CMDS:
                payload = header + payload
            data = pack(self.seqno, cmd, payload)
        else:
            if cmd == CONTROL:
                import base64

                enc = base64.b64encode(ecb_encrypt(self.key, payload))
                sign = hashlib.md5(b"data=" + enc + b"||lpv=3.1||" + self.key).hexdigest()[8:24].encode()
                payload = b"3.1" + sign + enc
            data = pack(self.seqno, cmd, payload)
        self.seqno += 1
        assert self.sock is not None
        self.sock.sendall(data)

    def _read(self, n: int, deadline: float) -> bytes:
        assert self.sock is not None
        out = b""
        while len(out) < n:
            left = deadline - time.monotonic()
            if left <= 0:
                raise socket.timeout("timed out")
            self.sock.settimeout(left)
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise TuyaError("Лампа закрила з'єднання: мабуть, не той ключ чи версія протоколу")
            out += chunk
        return out

    def _recv(self, deadline: float) -> Message:
        head = self._read(4, deadline)
        while head not in (PREFIX_55AA_BIN, PREFIX_6699_BIN):  # шукаємо початок кадру
            head = head[1:] + self._read(1, deadline)
        head += self._read((18 if head == PREFIX_6699_BIN else 16) - 4, deadline)
        total = frame_length(head)
        data = head + self._read(total - len(head), deadline)
        return unpack(data, key=self.key if self.v >= 3.4 else None)

    def _decode(self, msg: Message) -> dict | None:
        """JSON з відповіді пристрою (None — порожня відповідь-підтвердження)."""
        payload = msg.payload
        if not payload:
            return None
        v = self.v
        header = self.version.encode()
        try:
            if 3.4 <= v < 3.5:
                payload = ecb_decrypt(self.key, payload)
            if payload.startswith(b"3.1") and v < 3.2:
                import base64

                payload = ecb_decrypt(self.key, base64.b64decode(payload[19:]))
            elif payload.startswith(header):
                payload = payload[15:]
            if 3.2 <= v < 3.4:
                payload = ecb_decrypt(self.key, payload)
        except ValueError as e:
            if b"data unvalid" in payload:
                return {"_unvalid": True}
            raise TuyaKeyError("Не вдалося розшифрувати відповідь: не той ключ чи версія протоколу") from e
        if b"data unvalid" in payload:
            return {"_unvalid": True}
        try:
            data = json.loads(payload.decode("utf-8", "replace"))
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        if "dps" not in data and isinstance(data.get("data"), dict) and "dps" in data["data"]:
            data["dps"] = data["data"]["dps"]
        return data

    def _payload(self, cmd: int, dps: dict | None = None) -> tuple[int, bytes]:
        t = int(time.time())
        if self.v >= 3.4:
            if cmd == CONTROL:
                body = {"protocol": 5, "t": t, "data": {"dps": dps or {}}}
                cmd = CONTROL_NEW
            else:
                body = {}
                cmd = DP_QUERY_NEW
        elif cmd == CONTROL:
            body = {"devId": self.id, "uid": self.id, "t": str(t), "dps": dps or {}}
        elif self.device22:
            body = {"devId": self.id, "uid": self.id, "t": str(t),
                    "dps": {k: None for k in (self.dps_hint or ["1"])}}
            cmd = CONTROL_NEW
        else:
            body = {"gwId": self.id, "devId": self.id, "uid": self.id, "t": str(t)}
        return cmd, json.dumps(body, separators=(",", ":")).encode()

    def _drain(self) -> None:
        """Забрати те, що пристрій надіслав сам, поки з'єднання простоювало: повторний стан після
        попередньої команди, зміни з вимикача, застосунку чи власного таймера. Інакше таке старе
        повідомлення прочиталося б як відповідь на новий запит (і стан лампи «відкотився» б назад)."""
        assert self.sock is not None
        for _ in range(50):
            ready, _, _ = select.select([self.sock], [], [], 0)
            if not ready:
                return
            data = self._decode(self._recv(time.monotonic() + 1.0))
            got = data.get("dps") if data else None
            if isinstance(got, dict):
                self.pushed.update({str(k): v for k, v in got.items()})

    def take_pushed(self) -> dict:
        """Що пристрій повідомив сам (старіше за відповідь на останній запит)."""
        out, self.pushed = self.pushed, {}
        return out

    def _exchange(self, cmd: int, dps: dict | None) -> dict:
        """Надіслати команду й дочекатися стану. Повертає DPS, які повідомив пристрій."""
        if self.sock is None:
            self._connect()
        else:
            self._drain()
        wire_cmd, payload = self._payload(cmd, dps)
        self._send(wire_cmd, payload)
        deadline = time.monotonic() + self.timeout
        result: dict = {}
        early: dict = {}  # стан, що суперечить щойно надісланій команді: лампа надіслала його раніше
        acked = False
        while True:
            try:
                msg = self._recv(deadline)
            except socket.timeout:
                if acked or result or early:
                    return result  # команду прийнято, просто стан не надіслали
                raise
            data = self._decode(msg)
            if data and data.get("_unvalid"):
                if self.v < 3.4 and not self.device22:
                    self.device22 = True  # «device22»: стан просять інакше
                    return self._exchange(cmd, dps)
                raise TuyaError("Лампа не прийняла запит")
            if data is None:
                if msg.cmd in (wire_cmd, CONTROL, CONTROL_NEW):
                    acked = True
                    deadline = min(deadline, time.monotonic() + 0.6)  # трохи чекаємо на стан (пізній забере наступний запит)
                continue
            got = data.get("dps")
            if isinstance(got, dict):
                got = {str(k): v for k, v in got.items()}
                if (cmd == CONTROL and dps and msg.cmd == STATUS
                        and any(k in got and got[k] != v for k, v in dps.items())):
                    early.update(got)
                    self.pushed.update(got)
                    continue
                result.update(got)
            if cmd == DP_QUERY and isinstance(got, dict):
                return result
            if cmd == CONTROL and msg.cmd == STATUS and isinstance(got, dict):
                if not dps or all(k in result for k in dps):
                    return result
                deadline = min(deadline, time.monotonic() + 0.3)

    def _with_retry(self, cmd: int, dps: dict | None) -> dict:
        self.last_used = time.monotonic()
        reused = self.sock is not None
        try:
            return self._exchange(cmd, dps)
        except (OSError, TuyaError) as e:
            self.close()
            if not reused or isinstance(e, TuyaKeyError):
                if isinstance(e, socket.timeout):
                    raise TuyaError(f"Лампа не відповідає ({self.ip})") from e
                if isinstance(e, OSError):
                    raise TuyaError(f"Лампа не відповідає ({self.ip})") from e
                raise
            # з'єднання застаріло (лампу вимикали вимикачем) — пробуємо ще раз з новим
            try:
                return self._exchange(cmd, dps)
            except socket.timeout as e2:
                self.close()
                raise TuyaError(f"Лампа не відповідає ({self.ip})") from e2
            except OSError as e2:
                self.close()
                raise TuyaError(f"Лампа не відповідає ({self.ip})") from e2
            except TuyaError:
                self.close()
                raise
        finally:
            self.last_used = time.monotonic()

    def status(self) -> dict:
        return self._with_retry(DP_QUERY, None)

    def set(self, dps: dict) -> dict:
        return self._with_retry(CONTROL, {str(k): v for k, v in dps.items()})


# ---------------------------------------------------------------- пошук у мережі

def decode_broadcast(data: bytes) -> dict | None:
    """Оголошення пристрою (UDP 6666/6667/7000): {"gwId", "ip", "version", "productKey", ...}."""
    try:
        if data[:4] == PREFIX_6699_BIN:
            payload = unpack(data, key=UDP_KEY, retcode=None).payload.rstrip(b"\0")
        elif data[:4] == PREFIX_55AA_BIN:
            payload = unpack(data, retcode=True, check=False).payload
            if payload[:1] != b"{":
                payload = ecb_decrypt(UDP_KEY, payload)
        else:
            payload = ecb_decrypt(UDP_KEY, data)
        info = json.loads(payload.decode("utf-8", "replace"))
    except (TuyaError, ValueError, struct.error):
        return None
    if not isinstance(info, dict) or not info.get("gwId") or info.get("from") == "app":
        return None
    return info


def _broadcast_addresses(ips: list[str]) -> list[str]:
    out = ["255.255.255.255"]
    for ip in ips:
        try:
            net = ipaddress.ip_network(f"{ip}/24", strict=False)
            out.append(str(net.broadcast_address))
        except ValueError:
            pass
    return out


def listen(seconds: float, ips: list[str], want: set[str] | None = None) -> dict[str, dict]:
    """Слухати оголошення пристроїв Tuya. Пристрої 3.5 спершу треба попросити (порт 7000)."""
    found: dict[str, dict] = {}
    socks = []
    for port in (6666, 6667, 7000):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind(("", port))
            s.setblocking(False)
            socks.append(s)
        except OSError:
            s.close()
    if not socks:
        return found
    try:
        import selectors

        sel = selectors.DefaultSelector()
        for s in socks:
            sel.register(s, selectors.EVENT_READ)
        asked = 0.0
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if time.monotonic() - asked > 2.5:
                asked = time.monotonic()
                for ip in ips:
                    req = json.dumps({"from": "app", "ip": ip}).encode()
                    pkt = pack(0, REQ_DEVINFO, req, key=UDP_KEY, v35=True)
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
                        try:
                            out.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                            out.bind((ip, 0))
                            for addr in _broadcast_addresses([ip]):
                                out.sendto(pkt, (addr, 7000))
                        except OSError:
                            pass
            for key, _ in sel.select(timeout=0.3):
                try:
                    data, addr = key.fileobj.recvfrom(4096)  # type: ignore[union-attr]
                except OSError:
                    continue
                info = decode_broadcast(data)
                if not info:
                    continue
                info.setdefault("ip", addr[0])
                found[str(info["gwId"])] = info
                if want and want <= set(found):
                    return found
        sel.close()
    finally:
        for s in socks:
            s.close()
    return found


def scan_ports(ips: list[str], port: int = PORT, timeout: float = 0.6) -> list[str]:
    """IP у тих самих /24 мережах, де відкрито порт керування Tuya (якщо оголошень не чути)."""
    hosts: list[str] = []
    for ip in ips:
        try:
            net = ipaddress.ip_network(f"{ip}/24", strict=False)
        except ValueError:
            continue
        hosts += [str(h) for h in net.hosts() if str(h) != ip and str(h) not in hosts]

    def probe(host: str) -> str | None:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return host
        except OSError:
            return None

    if not hosts:
        return []
    with ThreadPoolExecutor(max_workers=64) as pool:
        return [h for h in pool.map(probe, hosts) if h]


def locate(dev_id: str, local_key: str, version: str | None, ips: list[str], seconds: float = 6.0) -> dict | None:
    """Знайти пристрій у мережі: {"ip", "version"}. Спершу слухаємо оголошення, потім перебираємо
    адреси з відкритим портом і питаємо стан нашим ключем."""
    heard = listen(seconds, ips, {dev_id}).get(dev_id)
    if heard and heard.get("ip"):
        return {"ip": heard["ip"], "version": str(heard.get("version") or version or "3.3")}
    candidates = scan_ports(ips)
    versions = [version] if version else ["3.3", "3.4", "3.5", "3.1"]
    lock = threading.Lock()
    result: list[dict] = []

    def try_host(host: str) -> None:
        for ver in versions:
            if result:
                return
            dev = Device(dev_id, local_key, host, ver, timeout=2.5)
            try:
                dps = dev.status()
            except (TuyaError, OSError):
                continue
            finally:
                dev.close()
            if dps:
                with lock:
                    result.append({"ip": host, "version": ver})
                return

    if candidates:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(try_host, candidates))
    return result[0] if result else None
