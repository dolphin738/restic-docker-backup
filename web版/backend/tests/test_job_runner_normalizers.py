"""job_runner 归一纯函数直接单测（C6，owner 2026-11-18 裁决 Q1/Q2 选项 1）。

事实核查：前序项已收敛大部分归一逻辑（mirror_ids→A5、duration→B1、failure_kind→E4，
keep 三处口径 A1 裁定有意不统一）。C6 的可交付价值不是搬移（parser 受红线 A6 约束
零 app import 不能共享、其余仅单消费者=hypothetical seam），而是给这些"只能经
submit→spawn restic 整链触达"的模块级纯函数补直接回归，锁住 A1/A2 口径不被改坏。
"""

from __future__ import annotations

import pytest

from app.constants import DEFAULT_GROUP_BY
from app.services.job_runner import (
    _as_keep_rule,
    _as_keep_tags,
    _as_optional_int,
    _resolve_group_by,
)


class TestAsOptionalInt:
    def test_int_float_passthrough(self) -> None:
        assert _as_optional_int(5) == 5
        assert _as_optional_int(3.9) == 3  # int() 截断

    @pytest.mark.parametrize("value", [None, "5", "abc", [], object()])
    def test_non_number_returns_none(self, value: object) -> None:
        assert _as_optional_int(value) is None


class TestAsKeepRule:
    @pytest.mark.parametrize("value,expected", [(3, 3), (1, 1), (2.9, 2)])
    def test_positive_int_is_rule(self, value: object, expected: int) -> None:
        assert _as_keep_rule(value) == expected

    # R-016 0 值口径：0/负/非法/缺失一律未启用（None），绝不产生 --keep-last 0（全删）
    @pytest.mark.parametrize("value", [0, -1, None, "5", "abc", []])
    def test_zero_negative_invalid_returns_none(self, value: object) -> None:
        assert _as_keep_rule(value) is None


class TestAsKeepTags:
    def test_strip_drop_empty_dedup_preserve_order(self) -> None:
        assert _as_keep_tags([" a ", "b", "a", "", "  "]) == ("a", "b")

    def test_single_string_accepted(self) -> None:
        assert _as_keep_tags("  daily  ") == ("daily",)

    def test_tuple_accepted_and_none_empty(self) -> None:
        assert _as_keep_tags(("x", "y")) == ("x", "y")
        assert _as_keep_tags(None) == ()


class TestResolveGroupBy:
    def test_params_win_over_policy(self) -> None:
        assert _resolve_group_by({"group_by": " tags "}, {"group_by": "host"}) == " tags "

    # A2 关键口径：空串是合法值（--group-by "" = 不分组），不能走 or 链被吞掉
    def test_empty_string_is_valid_not_fallback(self) -> None:
        assert _resolve_group_by({"group_by": ""}, {"group_by": "host"}) == ""

    def test_none_in_params_falls_to_policy(self) -> None:
        assert _resolve_group_by({"group_by": None}, {"group_by": "host"}) == "host"

    def test_both_missing_falls_to_default(self) -> None:
        assert _resolve_group_by({}, {}) == DEFAULT_GROUP_BY

    def test_policy_used_when_params_key_absent(self) -> None:
        assert _resolve_group_by({}, {"group_by": "paths"}) == "paths"
