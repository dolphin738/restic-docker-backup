"""P2⑥ 失效与写入同域：generation fencing 防止慢探测写回陈旧值。

审查报告 §4 P2⑥：invalidate（同步 clear）与持锁写入不在同一锁域，
慢探测期间发生失效，探测结束会把失效前的旧结果写回缓存（陈旧值复活）。
修复：模块级 generation 计数，失效时 ++，写回前比对捕获值，不匹配则丢弃。
"""

from __future__ import annotations

import asyncio

import pytest

from app.schemas.api_schemas import RepoStatusResponse
from app.services.snapshot_catalog import (
    SnapshotCatalog,
    invalidate_snapshot_catalog,
)


@pytest.fixture(autouse=True)
def _reset():
    import app.services.repo_status_cache as cache
    import app.services.snapshot_catalog as catalog

    cache.status_cache.clear()
    cache._status_generation = 0
    catalog._tag_counts_cache.clear()
    catalog._catalog_generation = 0
    yield
    cache.status_cache.clear()
    cache._status_generation = 0
    catalog._tag_counts_cache.clear()
    catalog._catalog_generation = 0


# ---------------- repo_status_cache ----------------

def test_write_cached_drops_stale_generation():
    """捕获 generation 后发生失效：旧探测的写回必须被丢弃。"""
    from app.services.repo_status_cache import (
        get_status_generation,
        invalidate_repo_status_cache,
        write_cached,
    )

    captured = get_status_generation()
    invalidate_repo_status_cache()  # generation++ + clear
    write_cached(
        "default",
        RepoStatusResponse(connected=True),
        captured_generation=captured,
    )
    import app.services.repo_status_cache as cache

    assert "default" not in cache.status_cache, "失效前的探测结果不应复活"


def test_write_cached_accepts_current_generation():
    """generation 未变时正常写入（不误伤正常路径）。"""
    from app.services.repo_status_cache import (
        get_status_generation,
        write_cached,
    )

    captured = get_status_generation()
    write_cached("default", RepoStatusResponse(connected=True), captured_generation=captured)
    import app.services.repo_status_cache as cache

    assert "default" in cache.status_cache


# ---------------- snapshot_catalog ----------------

class _GatedRestic:
    """进入探测后挂起，直到测试放行——模拟慢探测。"""

    def __init__(self, gate: asyncio.Event, entered: asyncio.Event) -> None:
        self._gate = gate
        self._entered = entered

    def build(self, verb, *, args, env_extras=None):  # noqa: ANN001, ANN202
        return ["restic", verb]

    async def run_json(self, argv, *, env, timeout_seconds, max_lines=200_000):  # noqa: ANN001, ANN202
        self._entered.set()
        await asyncio.wait_for(self._gate.wait(), timeout=5)
        return type("Probe", (), {"exit_code": 0, "lines": ('[{"id":"a","tags":["t"]}]',), "truncated": False})()


class _StubParser:
    def parse_snapshot_list(self, text):  # noqa: ANN001, ANN202
        return [type("Rec", (), {"snapshot_id": "a" * 16, "tags": ["t"]})()]


async def test_stale_snapshot_tally_not_written_after_invalidation():
    """探测进行中失效：探测结束时陈旧 tally 不写回缓存，但照常返回给本次调用方。"""
    import app.services.snapshot_catalog as catalog

    entered = asyncio.Event()
    gate = asyncio.Event()
    service = SnapshotCatalog()

    task = asyncio.create_task(
        service.snapshot_tally(
            restic=_GatedRestic(gate, entered),  # type: ignore[arg-type]
            parser=_StubParser(),  # type: ignore[arg-type]
            repo_id="default",
            repo_url="/data/repo",
            env={},
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=3)
    invalidate_snapshot_catalog()  # generation++ + clear（探测仍在途）
    gate.set()
    tally = await asyncio.wait_for(task, timeout=3)

    assert tally is not None and tally.total == 1  # 本次调用方仍拿到结果
    assert not catalog._tag_counts_cache, "失效前的探测结果不应复活"


class _FailingGatedRestic(_GatedRestic):
    """探测失败（exit!=0）且挂起——用于失败退避分支的 stale 回归。"""

    async def run_json(self, argv, *, env, timeout_seconds, max_lines=200_000):  # noqa: ANN001, ANN202
        self._entered.set()
        await asyncio.wait_for(self._gate.wait(), timeout=5)
        return type("Probe", (), {"exit_code": 1, "lines": (), "truncated": False})()


async def test_stale_failure_backoff_not_written_after_invalidation():
    """探测失败且期间失效：退避项不写回（失败次数不残留），返回 None 契约不变。"""
    import app.services.snapshot_catalog as catalog

    entered = asyncio.Event()
    gate = asyncio.Event()
    service = SnapshotCatalog()

    task = asyncio.create_task(
        service.snapshot_tally(
            restic=_FailingGatedRestic(gate, entered),  # type: ignore[arg-type]
            parser=_StubParser(),  # type: ignore[arg-type]
            repo_id="default",
            repo_url="/data/repo",
            env={},
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=3)
    invalidate_snapshot_catalog()
    gate.set()
    tally = await asyncio.wait_for(task, timeout=3)

    assert tally is None  # 契约不变：失败仍返回 None
    assert not catalog._tag_counts_cache, "失效前的失败退避项不应复活"


async def test_route_probe_invalidation_does_not_cache_stale(make_app, monkeypatch):
    """路由层：探测中失效 → 旧状态不写回缓存；后续请求应重新探测。"""
    from conftest import finish_bootstrap

    from app.services.repo_status_cache import invalidate_repo_status_cache

    ns = await make_app()
    await finish_bootstrap(ns)

    import app.routers.repos_status as route

    entered = asyncio.Event()
    gate = asyncio.Event()
    calls: list[str] = []

    async def fake_probe(request, repo_id):  # noqa: ANN001, ANN202
        calls.append(repo_id)
        if len(calls) == 1:
            entered.set()
            await asyncio.wait_for(gate.wait(), timeout=5)
        return RepoStatusResponse(connected=True)

    monkeypatch.setattr(route, "_probe_repo_status", fake_probe)

    task = asyncio.create_task(ns.client.get("/api/repos/default/status"))
    await asyncio.wait_for(entered.wait(), timeout=3)
    invalidate_repo_status_cache()  # 探测仍在途时失效
    gate.set()
    resp = await asyncio.wait_for(task, timeout=3)
    assert resp.status_code == 200

    import app.services.repo_status_cache as cache

    assert "default" not in cache.status_cache, "失效前的探测结果不应写回缓存"
    # 后续请求应重新探测（缓存未命中）
    resp2 = await ns.client.get("/api/repos/default/status")
    assert resp2.status_code == 200
    assert len(calls) == 2, f"失效后应重新探测，实际探测次数 {len(calls)}"
