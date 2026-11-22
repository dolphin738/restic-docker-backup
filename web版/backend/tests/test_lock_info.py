"""restic 锁元数据解析的黄金样本与畸形输入回归（纯函数，零 I/O）。"""

from __future__ import annotations

import pytest

from app.services.lock_info import LockInfo, parse_age_seconds, parse_lock_info

# 真机黄金样本（restic 0.19.1，仓库锁残留时 snapshots 的原样输出）
GOLDEN_LINES: list[str] = [
    "unable to create lock in backend: repository is already locked by PID 2229 on localhost by root (UID 0, GID 0)",
    "lock was created at 2026-11-21 19:53:12 (8h36m50.872441438s ago)",
    "storage ID c1bfa579",
    "the `unlock` command can be used to remove stale locks",
]

GOLDEN_AGE_SECONDS = 8 * 3600 + 36 * 60 + 50.872441438


def test_parse_lock_info_golden_sample_all_fields() -> None:
    """真机原文必须还原全部字段，且锁龄精确到纳秒级文本对应的秒数。"""
    lock = parse_lock_info(GOLDEN_LINES)
    assert isinstance(lock, LockInfo)
    assert lock.pid == 2229
    assert lock.host == "localhost"
    assert lock.user == "root"
    assert lock.uid == 0
    assert lock.gid == 0
    assert lock.created_at_raw == "2026-11-21 19:53:12"
    assert lock.age_seconds == pytest.approx(GOLDEN_AGE_SECONDS)
    assert lock.storage_id == "c1bfa579"


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["no lock here"],
        ["repository is already locked by PID 2229"],  # 缺 host / user / uid / gid
        GOLDEN_LINES[:1],  # 截断：只有首行，缺锁龄与 storage ID
        GOLDEN_LINES[:2],  # 截断：缺 storage ID 行
        [GOLDEN_LINES[0], GOLDEN_LINES[2]],  # 缺锁龄行
        [GOLDEN_LINES[0], "lock was created at 2026-11-21 19:53:12 (garbage ago)", GOLDEN_LINES[2]],
        [GOLDEN_LINES[0].replace("PID 2229", "PID xx"), *GOLDEN_LINES[1:]],
    ],
)
def test_parse_lock_info_returns_none_on_missing_or_malformed(lines: list[str]) -> None:
    """缺字段 / 截断 / 乱文 / 不可解析 pid 或锁龄：一律 None，绝不返回部分字段。"""
    assert parse_lock_info(lines) is None


def test_parse_lock_info_never_throws_on_odd_input() -> None:
    """非字符串行与 None 输入不得抛异常（探测原文可能夹带奇怪内容）。"""
    assert parse_lock_info(None) is None
    assert parse_lock_info([123, None, {"junk": 1}]) is None  # type: ignore[list-item]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1s", 1.0),
        ("2m", 120.0),
        ("3h", 10800.0),
        ("4d", 345600.0),
        ("1w", 604800.0),
        ("1y", 365 * 86400.0),
        ("8h36m50.872441438s", GOLDEN_AGE_SECONDS),
        ("8h36m50.872441438s ago", GOLDEN_AGE_SECONDS),
        ("0s", 0.0),
    ],
)
def test_parse_age_seconds_units(text: str, expected: float) -> None:
    """各时间单位按固定秒数累加（d/h/m/s/w/y），小数秒不丢精度。"""
    assert parse_age_seconds(text) == pytest.approx(expected)


@pytest.mark.parametrize("text", ["", "abc", "8x", "8hxx", "-1h", "ago", "8h 12m junk"])
def test_parse_age_seconds_malformed_returns_none(text: str) -> None:
    """畸形时长一律 None（不把半截文本当成可信锁龄）。"""
    assert parse_age_seconds(text) is None
