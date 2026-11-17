"""A3 类型派生单一真源 + 本地路径判定的直接护栏（2026-11-17）。

derive_repo_type 已迁至 utils/repo_type.py（repo_repo re-export 保持旧导入点）；
本测试钉住「真源可被上层零 DB 复用」与「repo_local_path 通用 scheme 判定」两条，
后者此前零直接测试。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.db.repositories.repo_repo import derive_repo_type as legacy_import
from app.services.repo_lifecycle import repo_local_path
from app.utils.repo_type import REPO_URL_PREFIXES, derive_repo_type


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("s3:https://ep/b", "s3"),
        ("gs:bucket:/p", "gcs"),  # restic 历史命名：gs: -> gcs
        ("RCLONE:remote:path", "rclone"),
        ("  Azure:container:/p  ", "azure"),
        ("/repo", "local"),
        ("", "local"),
        (None, "local"),
        ("unknown:thing", "local"),  # 未知前缀回落 local（分类，非校验）
    ],
)
def test_derive_repo_type_from_pure_util(url, expected):
    assert derive_repo_type(url) == expected
    assert legacy_import(url) == expected  # re-export 与真源同口径


def test_prefix_table_is_exhaustive_and_gs_maps_gcs() -> None:
    """前缀表 7 项覆盖 restic 全后端；gs: 必须映射到 gcs（易错点）。"""
    assert len(REPO_URL_PREFIXES) == 7
    assert dict((p, str(t)) for p, t in REPO_URL_PREFIXES)["gs:"] == "gcs"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("/srv/repo", Path("/srv/repo")),
        ("local:/srv/repo", Path("/srv/repo")),
        ("relative/repo", Path("relative/repo")),
        ("s3:https://ep/b", None),
        ("rest:http://host:8/", None),
        ("rclone:remote:path", None),
        ("https://example.com", None),  # 通用 scheme 判定天然覆盖
        ("", None),
    ],
)
def test_repo_local_path_scheme_guard(url, expected) -> None:
    """本地 FS 判定：只放行路径/local:/盘符，拒绝一切远程 scheme。"""
    assert repo_local_path(url) == expected
