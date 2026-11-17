"""ops.py prune 预览纯函数直接单测（D1，owner 2026-11-18 裁决 Q1/Q2 选项 1）。

事实核查：扫描「编排无法脱离请求上下文单测」对 rotate/copy 编排基本不成立
（test_ops_copy_key.py 已覆盖 reencrypt 不变量）；真正痛点是 _parse_prune_preview /
_human_to_bytes 这两个模块级纯函数零直接覆盖，只在 test_prune_preview.py 经 API 间接测。
物理搬进 services 只会造单消费者 hypothetical seam，故补直接单测复用真机 fixture，
把「prune 解析可独立回归」落地，安全热点 rotate 编排保持不动。
"""

from __future__ import annotations

import pytest

from app.routers.ops import _human_to_bytes, _parse_prune_preview

# restic 0.18.0 prune --dry-run 真机采集（与 test_prune_preview.py 同源口径）
CLEAN_LINES = [
    "to repack:             0 blobs / 0 B",
    "to delete:             0 blobs / 0 B",
    "total prune:           0 blobs / 0 B",
]
DIRTY_LINES = [
    "to delete:             3 blobs / 1.234 KiB",
    "total prune:           3 blobs / 1.234 KiB",
]


class TestHumanToBytes:
    @pytest.mark.parametrize("value,unit,expected", [
        (1, "B", 1),
        (2, "KB", 2000),
        (1.234, "KiB", 1263),
        (1, "MB", 1000**2),
        (3, "mib", 3 * 1024**2),  # 单位大小写不敏感
        (5, "UNKNOWN", 5),  # 未知单位按 1 倍
    ])
    def test_conversion(self, value: float, unit: str, expected: int) -> None:
        assert _human_to_bytes(value, unit) == expected


class TestParsePrunePreview:
    def test_clean_repo(self) -> None:
        result = _parse_prune_preview(CLEAN_LINES)
        assert result == {"would_remove_packs": 0, "freed_bytes": 0, "freed_text": "0 B", "clean": True}

    def test_dirty_repo_blobs_measure(self) -> None:
        result = _parse_prune_preview(DIRTY_LINES)
        assert result["would_remove_packs"] == 3
        assert result["freed_bytes"] == 1263
        assert result["freed_text"] == "1.234 KiB"
        assert result["clean"] is False

    @pytest.mark.parametrize("line", [
        "to delete: 7 packs",
        "will delete 7 packs",
        "will remove 7 blobs",
    ])
    def test_pack_count_phrasings(self, line: str) -> None:
        """待删块数多措辞兼容（0.15-0.17 版本浮动）。"""
        assert _parse_prune_preview([line])["would_remove_packs"] == 7

    @pytest.mark.parametrize("line,expected_bytes", [
        ("total prune: 3 blobs / 1 KiB", 1024),
        ("this removes 3 blobs / 500 B", 500),
        ("will free 2 MiB after this", 2 * 1024**2),
    ])
    def test_freed_bytes_phrasings(self, line: str, expected_bytes: int) -> None:
        assert _parse_prune_preview([line])["freed_bytes"] == expected_bytes

    def test_unrecognized_output_is_clean(self) -> None:
        """都不命中 → 视为无需回收（clean），不误报有可回收数据。"""
        result = _parse_prune_preview(["loading indexes...", "random noise"])
        assert result["clean"] is True
        assert result["would_remove_packs"] == 0
        assert result["freed_bytes"] is None
