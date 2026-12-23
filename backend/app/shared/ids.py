"""ID 生成。

对外契约要求 26 位 ULID（时间有序），统一走这里，避免各模块各造一套。
同毫秒内自增随机位，保证生成的 ID 字典序不倒退。
"""

from __future__ import annotations

import secrets
import threading
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_RANDOM_BITS = 80
_RANDOM_MASK = (1 << _RANDOM_BITS) - 1
_LOCK = threading.Lock()

_last_ms = 0
_last_random = 0


def new_ulid(timestamp_ms: int | None = None) -> str:
    """生成 26 位 Crockford Base32 ULID。"""
    global _last_ms, _last_random

    with _LOCK:
        now_ms = (
            timestamp_ms if timestamp_ms is not None else time.time_ns() // 1_000_000
        )
        if now_ms <= _last_ms:
            now_ms = _last_ms
            random_part = _last_random + 1
            if random_part > _RANDOM_MASK:
                # 同一毫秒内随机位用尽（实际不会发生），借用下一毫秒。
                now_ms += 1
                random_part = 0
        else:
            random_part = secrets.randbits(_RANDOM_BITS)

        _last_ms = now_ms
        _last_random = random_part

    value = ((now_ms & ((1 << 48) - 1)) << _RANDOM_BITS) | random_part
    chars = ["0"] * 26
    for index in range(25, -1, -1):
        chars[index] = _ALPHABET[value & 0x1F]
        value >>= 5
    return "".join(chars)


def new_prefixed_id(prefix: str) -> str:
    """生成 `{prefix}_{ulid}`，如 `book_01HX...`。"""
    return f"{prefix}_{new_ulid()}"
