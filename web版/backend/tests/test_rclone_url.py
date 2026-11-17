"""utils.rclone_url 与三消费者的解析口径一致性（A2 深化，owner 2026-11-17 确认）。

锁定 deep module 的边界语义（沿用 rclone_remote_of，原 test_remote_of_parses_prefix_exactly
的语义扩写），并断言两处宽松消费者（引用计数 / G4 探测）与 repoint 的 parse+compose
都走同一口径——防止再次出现「同一输入各给不同答案、无测试兜底」的漂移。
"""

from __future__ import annotations

import pytest

from app.routers.repos_shared import rclone_remote_of
from app.utils.rclone_url import RcloneUrlParts, compose, parse, remote_of
from app.utils.restore_units import _remote_name


@pytest.mark.parametrize(
    "url,expected",
    [
        ("rclone:foo:bucket", "foo"),
        ("rclone:foobar:bucket", "foobar"),  # 完整相等，foo 不误命中 foobar
        ("rclone:foo:bucket/nested", "foo"),
        ("rclone:foo:", "foo"),  # 宽松：path 可空
        ("RCLONE:foo:bucket", "foo"),  # 大小写不敏感
        ("  rclone:foo:bucket  ", "foo"),  # strip
        ("rclone:foo", None),  # 缺 path 段不识别
        ("rclone::bucket", None),  # 空 remote 不识别
        ("/data/repo", None),
        ("", None),
    ],
)
def test_parse_remote_semantics_single_source(url: str, expected: str | None) -> None:
    """parse/remote_of 的边界口径：与调用方无关，单一实现。"""
    assert remote_of(url) == expected
    parts = parse(url)
    assert (parts.remote if parts else None) == expected


def test_parse_keeps_path_verbatim_including_colons() -> None:
    """path 原文保全（含冒号），compose 可无损还原——repoint 换 remote 依赖此点。"""
    parts = parse("rclone:old:a:b:c")
    assert parts == RcloneUrlParts(remote="old", path="a:b:c")
    assert compose("new", parts.path) == "rclone:new:a:b:c"


def test_three_consumers_share_one_loose_semantics() -> None:
    """三消费者（引用计数 / G4 / 深层投影）对同一输入必须同答案。"""
    vectors = [
        "rclone:foo:bucket",
        "RCLONE:foo:bucket",
        "rclone:foo:",
        "rclone:foo",
        "rclone::bucket",
        "/data/repo",
    ]
    for url in vectors:
        assert rclone_remote_of(url) == remote_of(url), url
        assert _remote_name(url) == remote_of(url), url
