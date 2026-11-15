"""P1-7 等价基线：repo.url 取值与空值归一口径（11 处调用点的共同真源）。

事实核查：重构前后端 11 处重复 ``(repo.url if repo is not None else None) or ""``。
本文件先在「重构前」（票 1）用 ``get()`` 手写旧表达式钉住行为（全绿），
票 2 新增 ``ReposRepo.url_for()`` 后把断言改指向它，证明纯重构逐字节等价。

纪律：只经公开仓储方法观测；不锁内部结构、不写恒真断言。
"""

from __future__ import annotations

import pytest

from app.db.database import Database
from app.db.repositories.repo_repo import ReposRepo


@pytest.fixture()
async def repos(tmp_path):
    """独立库 + 已连接的 ReposRepo（每用例独占）。"""
    db = Database(tmp_path / "url_for.db")
    await db.connect()
    try:
        yield ReposRepo(db)
    finally:
        await db.close()


def _legacy_url(repo: object | None) -> str:
    """旧表达式的等价实现（独立真源）；用 getattr 容纳 None 行，对 Repo 同值。"""
    return (getattr(repo, "url", None) if repo is not None else None) or ""


async def test_url_for_missing_repo_returns_empty(repos):
    """基线①：仓库 id 不存在 → 空串。"""
    assert await repos.url_for("no-such-repo") == ""


async def test_url_for_row_without_url_returns_empty(repos):
    """基线②：仓库存在但 url 为空 → 空串。"""
    await repos.create("empty-url", "无地址仓", url=None)
    assert await repos.url_for("empty-url") == ""
    await repos.create("blank-url", "空串地址仓", url="")
    assert await repos.url_for("blank-url") == ""


@pytest.mark.parametrize(
    "url",
    [
        "/data/repo",
        "rclone:gd:backup",
        "rest:http://127.0.0.1:8000/",
        "  /with/spaces  ",  # 旧表达式不 strip；helper 不得偷偷改
    ],
)
async def test_url_for_configured_repo_returns_url_verbatim(repos, url):
    """基线③：已配置 url 原样返回（含远端、本地路径、带空白值）。"""
    await repos.create("configured", "已配置仓", url=url)
    assert await repos.url_for("configured") == url


async def test_url_for_matches_legacy_expression_on_all_inputs(repos):
    """基线④：与旧表达式在同一批输入上逐项相等（防 helper strip / normalize）。

    迁移后本用例改指向 ``url_for()`` 并保留 ``_legacy_url`` 作为独立真源，
    任何取值口径漂移都会转红。期望值逐条写死，不做自指比较。
    """
    await repos.create("a", "A", url="/repo-a")
    await repos.create("b", "B", url="")
    await repos.create("c", "C", url="  spaced  ")
    expected = {
        "missing": "",
        "a": "/repo-a",
        "b": "",
        "c": "  spaced  ",
    }
    for repo_id, want in expected.items():
        row = await repos.get(repo_id)
        assert _legacy_url(row) == want  # 独立真源：旧表达式
        assert await repos.url_for(repo_id) == want  # 新 helper
        assert await repos.url_for(repo_id) == _legacy_url(row)  # 两者逐项相等

