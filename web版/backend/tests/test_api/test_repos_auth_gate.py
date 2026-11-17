"""D5 删冗余鉴权声明后的 repos 端点专项护栏（2026-11-17）。

聚合器层的重复 dependencies 与 30 个 del-only session 参数已删；本测试钉住
repos 端点仍由「main.py include 层 + 端点 _PROTECTED」两层保护：
未登录 401、首启未改密 403（S4 红线）。
"""

from __future__ import annotations

from conftest import NEW_PASSWORD, ORIGIN


async def test_repos_endpoint_requires_session(app_client) -> None:
    """未登录访问 repos 域端点 → 401 UNAUTHORIZED。"""
    resp = await app_client.client.get("/api/repos/default/status")
    assert resp.status_code == 401
    assert resp.json()["code"] == "UNAUTHORIZED"


async def test_repos_endpoint_blocked_during_bootstrap(app_client) -> None:
    """首启未改密：登录成功但 must_change=1 → repos 端点仍 403。"""
    boot = await app_client.client.get("/api/auth/bootstrap")
    password = boot.json()["password"]
    login = await app_client.client.post(
        "/api/auth/login", json={"password": password}, headers=ORIGIN
    )
    assert login.status_code == 200

    resp = await app_client.client.get("/api/repos/default/status")
    assert resp.status_code == 403
    assert resp.json()["code"] == "BOOTSTRAP_REQUIRED"


async def test_repos_endpoint_ok_after_bootstrap(app_client) -> None:
    """完成首启改密后同一端点可达（证明保护没把正常路径也挡死）。"""
    from conftest import finish_bootstrap

    await finish_bootstrap(app_client)
    resp = await app_client.client.get("/api/repos/default/status")
    assert resp.status_code == 200
