"""A5 镜像仓 id 归一单一真源测试（2026-11-17）。

验证 utils.mirror_ids 的 strict 双模式与两处调用方（写侧 / 运行期）行为等价基线；
另外三处（task_repo._load_list / restore_units._mirror_ids / repo_repo.json_each）
是不同阶段的职责，不在本模块范围。
"""

from __future__ import annotations

import pytest

from app.constants import MIRROR_REPO_IDS_MAX
from app.utils.mirror_ids import MirrorIdsError, normalize_mirror_ids


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ()),
        (["mir", "src", "mir", "", "  mir  "], ("mir", "src")),
        ('["a", "b"]', ("a", "b")),
        (("a", "b", "a"), ("a", "b")),
    ],
)
def test_normalize_both_modes_agree_on_valid_input(value, expected) -> None:
    """合法输入下两模式结果一致（保序去重）。"""
    assert normalize_mirror_ids(value, strict=True) == expected
    assert normalize_mirror_ids(value, strict=False) == expected


@pytest.mark.parametrize("bad", ["not-json", "5", '"a"', 1.5, 9, {"a": 1}])
def test_strict_rejects_bad_shape_relaxed_tolerates(bad) -> None:  # noqa: ANN001
    """写侧 fail-fast，运行期容错空。"""
    with pytest.raises(MirrorIdsError, match="字符串数组"):
        normalize_mirror_ids(bad, strict=True)
    assert normalize_mirror_ids(bad, strict=False) == ()


def test_over_max_strict_rejects_relaxed_truncates() -> None:
    """超限：写侧报错（不静默截），运行期截断到 MAX。"""
    ids = [f"r{i}" for i in range(MIRROR_REPO_IDS_MAX + 2)]
    with pytest.raises(MirrorIdsError, match="上限"):
        normalize_mirror_ids(ids, strict=True)
    assert normalize_mirror_ids(ids, strict=False) == tuple(ids[:MIRROR_REPO_IDS_MAX])


def test_error_carries_api_error_surface() -> None:
    """MirrorIdsError 携带与旧写侧逐字节一致的 message/data。"""
    with pytest.raises(MirrorIdsError) as exc:
        normalize_mirror_ids(["a", "b", "c", "d"], strict=True)
    assert exc.value.data == {"field": "mirror_repo_ids", "count": 4}
