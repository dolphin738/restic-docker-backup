"""游标分页编码（§5.0 分页约定）：偏移游标的不透明编码（E18/E20 共用）。

编码方式与 E18 快照文件树的既有实现一致（base64 urlsafe 的数字偏移）——两条
端点共用同一实现，避免同一游标串在两处语义漂移（A 系列单一实现点纪律）。
"""

from __future__ import annotations

import base64


def b64_encode_text(text: str) -> str:
    """把任意文本编码为 URL 安全的 base64 字符串（游标编码的唯一原语）。

    偏移游标（本模块）与名称游标（``app.services.dir_scan``）语义不同，
    但共用这一对编解码原语，避免 base64 字面散落两处（审查清单 P2-16）。
    """
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("utf-8")


def b64_decode_text(cursor: str) -> str:
    """把 URL 安全 base64 游标还原为文本；损坏时抛异常由调用方兜底。"""
    return base64.urlsafe_b64decode(cursor.encode("utf-8")).decode("utf-8")


def encode_cursor(offset: int) -> str:
    """把下页起始下标编码为不透明游标。"""
    return b64_encode_text(str(offset))


def decode_cursor(cursor: str | None, max_offset: int) -> int:
    """把不透明游标换算为起始下标（不可解析回落 0，越界钳到 max_offset）。"""
    if not cursor:
        return 0
    try:
        decoded = int(b64_decode_text(cursor))
    except Exception:  # noqa: BLE001 - 游标损坏直接从头返回，不报错
        return 0
    return max(0, min(decoded, max_offset))
