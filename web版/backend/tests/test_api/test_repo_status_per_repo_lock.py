"""P2① E30 仓库状态探测锁按 repo_id 分桶——慢仓库不再阻塞其它仓库。

审查报告 §4 P2①：旧实现用模块级全局 status_lock 包住探测（15s cat config +
30s stats），一个慢仓库会把所有其它仓库的状态探测全部堵住。修复后改为 per-repo 锁，
同仓仍单飞去重、跨仓互不阻塞。
"""

from __future__ import annotations

import asyncio

import pytest
from conftest import finish_bootstrap

from app.schemas.api_schemas import RepoStatusResponse


@pytest.fixture(autouse=True)
def _reset_status_state():
    """用例间清空 TTL 缓存与惰性锁分桶，避免相互污染。"""
    import app.services.repo_status_cache as cache

    cache.status_cache.clear()
    if hasattr(cache, "_status_locks"):
        cache._status_locks.clear()
    yield
    cache.status_cache.clear()
    if hasattr(cache, "_status_locks"):
        cache._status_locks.clear()


async def test_slow_repo_does_not_block_another_repo(make_app, monkeypatch):
    """慢仓库探测挂起时，另一仓库必须立即返回（全局锁下会一直等）。"""
    ns = await make_app()
    await finish_bootstrap(ns)

    import app.routers.repos_status as route

    slow_entered = asyncio.Event()
    release_slow = asyncio.Event()

    async def fake_probe(request, repo_id):  # noqa: ANN001, ANN202
        if repo_id == "slow":
            slow_entered.set()
            await asyncio.wait_for(release_slow.wait(), timeout=5)
        return RepoStatusResponse()

    monkeypatch.setattr(route, "_probe_repo_status", fake_probe)

    slow_task = asyncio.create_task(ns.client.get("/api/repos/slow/status"))
    await asyncio.wait_for(slow_entered.wait(), timeout=3)  # slow 已持锁进入探测

    # 关键断言：另一仓库在短时间内完成（旧全局锁下会被 slow 堵到超时）
    fast = await asyncio.wait_for(ns.client.get("/api/repos/fast/status"), timeout=1.5)
    assert fast.status_code == 200

    release_slow.set()
    slow = await slow_task
    assert slow.status_code == 200


async def test_same_repo_concurrent_probe_is_deduped(make_app, monkeypatch):
    """同一仓库并发请求仍单飞：探测只跑一次（per-repo 锁 + 双检）。"""
    ns = await make_app()
    await finish_bootstrap(ns)

    import app.routers.repos_status as route

    calls: list[str] = []
    entered = asyncio.Event()
    release = asyncio.Event()
    t2_reached_lock = asyncio.Event()

    original_lock = route.repo_status_lock("same")

    async def fake_probe(request, repo_id):  # noqa: ANN001, ANN202
        calls.append(repo_id)
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        return RepoStatusResponse()

    # 包装锁的 acquire，第二次 acquire 即 t2 到达等锁点（替代脆弱的 sleep(0)×2）
    real_acquire = original_lock.acquire
    acquire_count = 0

    async def tracking_acquire():  # noqa: ANN202
        nonlocal acquire_count
        acquire_count += 1
        if acquire_count >= 2:
            t2_reached_lock.set()
        return await real_acquire()

    monkeypatch.setattr(original_lock, "acquire", tracking_acquire)
    monkeypatch.setattr(route, "_probe_repo_status", fake_probe)

    t1 = asyncio.create_task(ns.client.get("/api/repos/same/status"))
    await asyncio.wait_for(entered.wait(), timeout=3)
    t2 = asyncio.create_task(ns.client.get("/api/repos/same/status"))
    await asyncio.wait_for(t2_reached_lock.wait(), timeout=3)  # t2 确实走到等锁点
    release.set()

    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.status_code == 200 and r2.status_code == 200
    assert calls == ["same"], f"同仓并发应单飞去重，实际探测了 {calls}"


def test_repo_status_lock_is_per_repo_and_stable():
    """惰性分桶：同 repo_id 同一把锁，不同 repo_id 不同锁。"""
    from app.services.repo_status_cache import repo_status_lock

    a1 = repo_status_lock("repo-a")
    a2 = repo_status_lock("repo-a")
    b = repo_status_lock("repo-b")
    assert a1 is a2
    assert a1 is not b
