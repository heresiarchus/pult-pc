"""Вшити адресу й ключ ПК у готовий підписаний APK, не перепідписуючи його.

Підпис APK (схеми v2/v3) лежить в «APK Signing Block» між файлами архіву й центральним каталогом.
Підпис покриває все, крім самого цього блоку, а пари «ID → значення» в ньому, які Android не знає,
ігноруються. Тож ПК додає туди свою пару з даними для застосунку, і підпис лишається дійсним.
Застосунок читає її з власного APK під час першого запуску (ApkPayload.java).
"""
from __future__ import annotations

import struct

MAGIC = b"APK Sig Block 42"
PULT_ID = 0x50554C54     # "PULT": наші дані (JSON)
PADDING_ID = 0x42726577  # вирівнювання, яке додає apksigner
EOCD_SIG = b"PK\x05\x06"


def _eocd(apk: bytes) -> int:
    start = max(0, len(apk) - 22 - 0xFFFF)
    pos = apk.rfind(EOCD_SIG, start)
    while pos >= 0:
        comment = struct.unpack_from("<H", apk, pos + 20)[0]
        if pos + 22 + comment == len(apk):
            return pos
        pos = apk.rfind(EOCD_SIG, start, pos)
    raise ValueError("це не ZIP-архів")


def _block(apk: bytes) -> tuple[int, int, list[tuple[int, bytes]]]:
    """(початок блоку підпису, зсув центрального каталогу, пари ID → значення)."""
    eocd = _eocd(apk)
    cd_offset = struct.unpack_from("<I", apk, eocd + 16)[0]
    if cd_offset < 32 or apk[cd_offset - 16:cd_offset] != MAGIC:
        raise ValueError("APK не підписано схемою v2 або новішою")
    size = struct.unpack_from("<Q", apk, cd_offset - 24)[0]
    start = cd_offset - size - 8
    if start < 0 or struct.unpack_from("<Q", apk, start)[0] != size:
        raise ValueError("пошкоджений блок підпису APK")
    pairs, pos, end = [], start + 8, cd_offset - 24
    while pos < end:
        n, pid = struct.unpack_from("<QI", apk, pos)
        if n < 4 or pos + 8 + n > end:
            raise ValueError("пошкоджений блок підпису APK")
        pairs.append((pid, apk[pos + 12:pos + 8 + n]))
        pos += 8 + n
    return start, cd_offset, pairs


def read(apk: bytes, block_id: int = PULT_ID) -> bytes | None:
    return next((v for pid, v in _block(apk)[2] if pid == block_id), None)


def inject(apk: bytes, value: bytes, block_id: int = PULT_ID) -> bytes:
    start, cd_offset, pairs = _block(apk)
    had_padding = any(pid == PADDING_ID for pid, _ in pairs)
    pairs = [(pid, v) for pid, v in pairs if pid not in (block_id, PADDING_ID)] + [(block_id, value)]
    body = b"".join(struct.pack("<QI", 4 + len(v), pid) + v for pid, v in pairs)
    if had_padding:  # як і apksigner, тримаємо розмір блоку кратним 4096
        pad = -(8 + len(body) + 8 + 16) % 4096
        if pad and pad < 12:
            pad += 4096
        if pad:
            body += struct.pack("<QI", pad - 8, PADDING_ID) + bytes(pad - 12)
    size = len(body) + 8 + 16
    block = struct.pack("<Q", size) + body + struct.pack("<Q", size) + MAGIC
    out = bytearray(apk[:start] + block + apk[cd_offset:])
    eocd = _eocd(bytes(out))
    struct.pack_into("<I", out, eocd + 16, start + len(block))  # новий зсув центрального каталогу
    return bytes(out)
