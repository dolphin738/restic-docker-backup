"""公开安全助手直接单测（B1：_assert_safe_value / _normalize_duration 升公开）。

此前 assert_safe_value 无直接测试（仅经 ResticCmd.build 间接）。本文件锁住两个
公开出口的行为：flag/控制字符注入拒绝（S2）、duration 形态与全零归一。
"""

from __future__ import annotations

import pytest

from app.errors import ValidationError
from app.services.restic import assert_safe_value, normalize_duration


@pytest.mark.parametrize("bad", ["-evil", "--flag", "a\x00b", "a\nb", "a\rb"])
def test_assert_safe_value_rejects_injection(bad: str) -> None:
    with pytest.raises(ValidationError):
        assert_safe_value(bad, "tag")


def test_assert_safe_value_returns_valid_unchanged() -> None:
    assert assert_safe_value("normal-value", "tag") == "normal-value"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1y5m7d2h", "1y5m7d2h"),
        ("", None),
        (None, None),
        ("0d", None),  # 全零 = 未启用
    ],
)
def test_normalize_duration_public(value, expected) -> None:
    assert normalize_duration(value, "keep_within") == expected


def test_normalize_duration_rejects_duplicate_unit() -> None:
    with pytest.raises(ValidationError):
        normalize_duration("2y3y", "keep_within")
